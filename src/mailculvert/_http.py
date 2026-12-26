from __future__ import annotations

import io
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPResponse
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from ._net import Connection, Deadline, connect

_MAX_BODY = 256 * 1024
# Resend refuses requests without one.
_USER_AGENT = "mailculvert-python"
# Answers such as `100 Continue` and `103 Early Hints`, which come before the real one. After 101 it is not HTTP.
_INTERIM = re.compile(rb"(?:HTTP/1\.1 1(?!01)[0-9]{2}[^\n]*\n(?:(?!\r?\n)[^\n]*\n)*\r?\n)+")
_INTERIM_START = b"HTTP/1.1 1"
_MAX_INTERIM = 16 * 1024


@dataclass(frozen=True, slots=True)
class Request:
    method: Literal["GET", "POST"]
    url: str
    # With the credentials.
    headers: Mapping[str, str] = field(repr=False)
    body: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    headers: Mapping[str, str]
    """With names in lower case."""
    body: str | None
    """``None`` when it broke off or was too large."""


@dataclass(frozen=True, slots=True)
class NoAnswer:
    is_sent: bool
    """Whether the vendor can have got anything."""
    reason: str


class _Reader(io.RawIOBase):
    def __init__(self, connection: Connection, deadline: Deadline, early: bytes) -> None:
        self._connection = connection
        self._deadline = deadline
        self._early = early

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self._early:
            size = min(len(buffer), len(self._early))
            buffer[:size], self._early = self._early[:size], self._early[size:]
            return size
        return self._connection.receive_into(memoryview(buffer), self._deadline)


class _Socket:
    """What ``http.client`` uses of a socket, with one time limit for all of it."""

    def __init__(self, connection: Connection, deadline: Deadline) -> None:
        self._connection = connection
        self._deadline = deadline
        self._early = b""

    def sendall(self, data: bytes | memoryview) -> None:
        if self._connection.send_until_answered(data, self._deadline, self._is_answer) is not None:
            raise ConnectionError("the connection was closed")

    def _is_answer(self, received: bytes) -> bool:
        """Whether the vendor has closed or begun its real answer. It may come in pieces."""
        early = self._early + received
        interim = _INTERIM.match(early)
        self._early = early[interim.end() :] if interim else early
        is_open = _INTERIM_START.startswith(self._early[: len(_INTERIM_START)]) and len(self._early) < _MAX_INTERIM
        return not received or not is_open

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(_Reader(self._connection, self._deadline, self._early))

    def close(self) -> None:
        """``http.client`` calls this before the body has been read."""


def exchange(
    request: Request, deadline: Deadline, on_hand_over: Callable[[], object] = lambda: None
) -> Answer | NoAnswer:
    """One request on a connection of its own, without redirects, repetitions and proxies.

    The connection is opened first, so that a failure says for certain whether the vendor can have got anything.
    ``on_hand_over`` is called just before it can.
    """
    url = urlsplit(request.url)
    is_tls = url.scheme == "https"
    try:
        connection = connect(url.hostname or "", url.port or (443 if is_tls else 80), tls=is_tls, deadline=deadline)
    except OSError as error:
        return NoAnswer(False, _text_of(error))
    try:
        try:
            deadline.left()
            if connection.receive_now() is not None:
                return NoAnswer(False, "the connection ended before the request")
        except OSError as error:
            return NoAnswer(False, _text_of(error))
        on_hand_over()
        return _ask(connection, request, url.netloc, url.path + (f"?{url.query}" if url.query else ""), deadline)
    finally:
        connection.close()


def _ask(connection: Connection, request: Request, host: str, path: str, deadline: Deadline) -> Answer | NoAnswer:
    client = HTTPConnection(host)
    client.auto_open = 0
    sock = _Socket(connection, deadline)
    client.sock = cast(Any, sock)
    client.putrequest(request.method, path, skip_host=True, skip_accept_encoding=True)
    length = {} if request.body is None else {"content-length": str(len(request.body))}
    # Tools that report errors show the variables of each frame. So no variable has all headers, and the last one, which
    # stays in `value`, is harmless.
    for name, value in {
        "host": host,
        "user-agent": _USER_AGENT,
        **request.headers,
        **length,
        "connection": "close",
    }.items():
        client.putheader(name, value)
    problem: Exception | None = None
    try:
        # Not with the body: `http.client` would keep the headers in a variable until all of it has been sent.
        client.endheaders()
        if request.body is not None:
            sock.sendall(memoryview(request.body))
    except OSError as error:
        # A vendor that takes no more, such as one that refuses the key or the size, may have said why.
        problem = error
    try:
        response = client.getresponse()
        while 101 < response.status < 200:
            # `http.client` reads past 100 only. Without headers it begins anew.
            response.headers = response.msg = cast(Any, None)
            response.begin()
    except (OSError, HTTPException, ValueError) as error:
        return NoAnswer(True, _text_of(problem or error))
    found: dict[str, str] = {}
    for name, value in response.getheaders():
        found.setdefault(name.lower(), value)
    # The status counts from here on, whatever becomes of the connection.
    return Answer(response.status, found, _body_of(response))


def _body_of(response: HTTPResponse) -> str | None:
    try:
        body = response.read(_MAX_BODY + 1)
    except (OSError, HTTPException, ValueError):
        return None
    # `read` with a size does not say that the body is shorter than announced.
    if len(body) > _MAX_BODY or response.length:
        return None
    return body.decode(errors="replace")


def _text_of(error: Exception) -> str:
    return str(error) or type(error).__name__

"""Vendors and mail servers on this machine."""

from __future__ import annotations

import re
import socket
import ssl
import subprocess
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal, TypeAlias

from mailculvert import Event

# Not a `Message`, because type checkers let nobody add a field to one that may have it already.
MESSAGE: dict[str, Any] = {"to": "b@example.net", "subject": "Hello", "text": "canary-body"}


def brevo(url: str, **more: Any) -> Any:
    account = {"provider": "brevo", "api_key": "xkeysib-Canary123", "from": "Shop <shop@example.com>", "base_url": url}
    return {**account, **more}


def resend(url: str, **more: Any) -> Any:
    return brevo(url, **{"provider": "resend", "api_key": "re_Canary123", **more})


def smtp(port: int, **more: Any) -> Any:
    """Without a user when ``username`` is ``None``."""
    account = {
        "provider": "smtp",
        "host": "127.0.0.1",
        "port": port,
        "security": "none",
        "username": "user",
        "password": "canary-password",
        "from": "Shop <shop@example.com>",
        **more,
    }
    return {name: value for name, value in account.items() if value is not None}


class Recorder(list[Event]):
    __call__ = list.append

    @property
    def types(self) -> list[str]:
        return [event.type for event in self]


def closed_port() -> int:
    """One at which nobody listens."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        return int(server.getsockname()[1])


@dataclass(frozen=True)
class Certificate:
    key: Path
    cert: Path

    def context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        return context


def certificate(directory: Path, name: str) -> Certificate:
    """One that signs itself, for a name and for 127.0.0.1 if the name is ``localhost``."""
    directory.mkdir()
    made = Certificate(directory / "key.pem", directory / "cert.pem")
    names = "DNS:localhost,IP:127.0.0.1" if name == "localhost" else f"DNS:{name}"
    command = ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    command += ["-days", "2"]
    command += ["-subj", f"/CN={name}", "-addext", f"subjectAltName={names}"]
    command += ["-addext", "keyUsage=critical,digitalSignature,keyCertSign"]
    subprocess.run([*command, "-keyout", str(made.key), "-out", str(made.cert)], check=True, capture_output=True)
    return made


# HTTP ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes


@dataclass(frozen=True)
class Say:
    status: int
    body: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)


# An answer, or the end of the connection without one.
Do: TypeAlias = Say | Literal["lose", "hang"]
BREVO_OK = Say(201, '{"messageId":"<1@relay>"}')


@dataclass
class Vendor:
    url: str
    requests: list[Seen]


# SMTP ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Last:
    """After this text the connection is closed."""

    text: str


SmtpSay: TypeAlias = str | Last | None
"""``close`` and ``hang`` end or freeze the connection; ``None`` stands for the usual reply."""
Script: TypeAlias = Callable[[str], SmtpSay]


def when(start: str, say: SmtpSay) -> Script:
    """``say`` for commands that begin like this."""
    return lambda command: say if command.startswith(start) else None


@dataclass
class MailServer:
    port: int
    # Commands of all connections; `DOT` for the end of a message.
    commands: list[str] = field(default_factory=list)
    # Messages as they came, with stuffed dots.
    bodies: list[bytes] = field(default_factory=list)
    # Nobody waits for the goodbye, so it can come after the result.
    has_quit: threading.Event = field(default_factory=threading.Event)


class Servers:
    def __init__(self) -> None:
        self._over = threading.Event()
        self._ends: list[Callable[[], object]] = []
        self._threads: list[threading.Thread] = []

    def __enter__(self) -> Servers:
        return self

    def __exit__(self, *_: object) -> None:
        self._over.set()
        for end in self._ends:
            end()
        for thread in self._threads:
            thread.join(5)

    def _start(self, work: Callable[..., object], *arguments: object) -> None:
        thread = threading.Thread(target=work, args=arguments, daemon=True)
        self._threads.append(thread)
        thread.start()

    def vendor(self, answer: Callable[[Seen, int], Do] | Do, tls: Certificate | None = None) -> Vendor:
        """The number of the request counts from zero."""
        requests: list[Seen] = []
        over = self._over
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                headers = {name.lower(): value for name, value in self.headers.items()}
                seen = Seen(self.command, self.path, headers, body)
                with lock:
                    index = len(requests)
                    requests.append(seen)
                what = answer(seen, index) if callable(answer) else answer
                self.close_connection = True
                if what == "lose":
                    return
                if what == "hang":
                    over.wait()
                    return
                assert isinstance(what, Say)
                with suppress(OSError):
                    self.send_response(what.status)
                    for name, value in what.headers.items():
                        self.send_header(name, value)
                    self.send_header("content-length", str(len(what.body.encode())))
                    self.end_headers()
                    self.wfile.write(what.body.encode())

            do_GET = do_POST = _answer

            def log_message(self, *_: object) -> None:
                pass

        class Server(ThreadingHTTPServer):
            request_queue_size = 128

            def handle_error(self, *_: object) -> None:
                """A client that refuses the certificate."""

            def finish_request(self, request: Any, client_address: Any) -> None:
                # Here and not at the listener, whose thread would stop for everybody.
                if tls:
                    with tls.context().wrap_socket(request, server_side=True) as secured:
                        super().finish_request(secured, client_address)
                else:
                    super().finish_request(request, client_address)

        server = Server(("127.0.0.1", 0), Handler)
        self._start(server.serve_forever, 0.01)
        self._ends += [server.shutdown, server.server_close]
        return Vendor(f"{'https' if tls else 'http'}://127.0.0.1:{server.server_port}", requests)

    def raw(self, converse: Callable[[socket.socket], None]) -> int:
        """A server that does with each connection what a test says. The port."""
        listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        opened: list[socket.socket] = []

        def handle(connection: socket.socket) -> None:
            with connection, suppress(OSError, ValueError):
                converse(connection)

        def accept() -> None:
            with suppress(OSError):
                while True:
                    connection, _ = listener.accept()
                    opened.append(connection)
                    self._start(handle, connection)

        def end() -> None:
            for one in (listener, *opened):
                with suppress(OSError):
                    one.shutdown(socket.SHUT_RDWR)
            listener.close()

        self._start(accept)
        self._ends.append(end)
        return int(listener.getsockname()[1])

    def wait(self, seconds: float) -> None:
        self._over.wait(seconds)

    def mail(
        self,
        script: Script = lambda _: None,
        *,
        extensions: tuple[str, ...] = ("SIZE 1000000", "AUTH PLAIN LOGIN"),
        security: Literal["tls", "starttls", "none"] = "none",
        tls: Certificate | None = None,
    ) -> MailServer:
        server = MailServer(0)

        def usual(command: str, is_secure: bool) -> str:
            verb = re.split("[ :]", command)[0].upper()
            if verb == "EHLO":
                lines = ["hello", *extensions, *(["STARTTLS"] if security == "starttls" and not is_secure else [])]
                return "\r\n".join(f"250{' ' if i == len(lines) else '-'}{line}" for i, line in enumerate(lines, 1))
            if verb == "AUTH":
                return "334 VXNlcm5hbWU6" if command.upper() == "AUTH LOGIN" else "235 2.7.0 welcome"
            return {"GREETING": "220 ready", "STARTTLS": "220 go", "DATA": "354 go", "QUIT": "221 bye"}.get(
                verb, "250 2.0.0 OK"
            )

        def converse(connection: socket.socket) -> None:
            is_secure = security == "tls"
            if is_secure:
                assert tls
                connection = tls.context().wrap_socket(connection, server_side=True)
            with connection:
                if session(connection, is_secure, greets=True) == "secure":
                    assert tls
                    with tls.context().wrap_socket(connection, server_side=True) as secured:
                        session(secured, True, greets=False)

        def session(connection: socket.socket, is_secure: bool, greets: bool) -> str | None:
            received = connection.makefile("rb")
            steps = 0
            command = "GREETING"
            while True:
                if greets:
                    say = script(command)
                    if say is None and steps:
                        steps -= 1
                        say = "334 UGFzc3dvcmQ6" if steps else "235 2.7.0 welcome"
                    if say is None:
                        say = usual(command, is_secure)
                    if command.upper() == "AUTH LOGIN":
                        steps = 2
                    if say == "hang":
                        self._over.wait()
                        return None
                    if say == "close":
                        return None
                    if isinstance(say, Last):
                        connection.sendall(f"{say.text}\r\n".encode())
                        return None
                    connection.sendall(f"{say}\r\n".encode())
                    if command == "STARTTLS" and say.startswith("220"):
                        return "secure"
                    if command == "QUIT":
                        server.has_quit.set()
                        return None
                    if command == "DATA" and say.startswith("354"):
                        body = b""
                        while (line := received.readline()) != b".\r\n":
                            if not line:
                                return None
                            body += line
                        server.bodies.append(body)
                        command = "DOT"
                        server.commands.append(command)
                        continue
                greets = True
                line = received.readline()
                if not line:
                    return None
                command = line.decode().removesuffix("\r\n")
                server.commands.append(command)

        server.port = self.raw(converse)
        return server

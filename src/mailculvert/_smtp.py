"""SMTP, only as far as it takes to know for certain whether a server has taken a message.

``smtplib`` hides that: it does not tell a failure before the final dot from one behind it, and its timeout begins
anew with every byte.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from ._errors import SPACE, Outcome
from ._net import Connection, Deadline, connect
from ._reply import Rejection, Reply

Security: TypeAlias = Literal["tls", "starttls", "none"]
# `connection` is the greeting, EHLO and STARTTLS; `message` is MAIL, DATA and the final dot.
Stage: TypeAlias = Literal["connection", "auth", "message", "recipient"]


@dataclass(frozen=True, slots=True)
class Server:
    host: str
    port: int
    security: Security
    username: str | None = None
    password: str | None = field(default=None, repr=False)


# For each reply before the message is handed over. After that only the time of the whole call counts.
_REPLY_TIMEOUT = 30.0
_QUIT_TIMEOUT = 5.0
# Eight times what RFC 5321 allows.
_MAX_LINE = 4096
_MAX_REPLY = 64 * 1024

# Classes of replies --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SmtpReply:
    code: int
    enhanced: str
    """Such as ``5.7.1``, or empty."""
    text: str
    lines: tuple[str, ...] = ()
    """The text of each line, also of empty ones."""

    def __str__(self) -> str:
        return " ".join(part for part in (str(self.code), self.enhanced, self.text) if part)

    @property
    def is_too_many(self) -> bool:
        """RFC 5321 section 4.5.3.1.10: too many recipients. It is about the message and not about this one."""
        return self.enhanced == "5.5.3" or (self.code == 552 and not self.enhanced)


def classify(provider: str, stage: Stage, reply: SmtpReply) -> Outcome:
    """What a refusal (400 and above) means. The text counts for Gmail only, which documents its texts."""
    code, enhanced = reply.code, reply.enhanced
    if stage == "recipient" and reply.is_too_many:
        return "unsuitable"
    if provider == "gmail" and (own := _classify_gmail(reply)):
        return own
    # Servers that lost the sign-in answer with these at any stage.
    if code in (525, 530, 534, 535, 538):
        return "auth"
    if code < 500:
        if enhanced in ("4.3.2", "4.4.5", "4.7.28") or code == 432 or (code == 454 and stage == "message"):
            return "throttled"
        return "deferred" if stage == "recipient" and code != 421 else "transient"
    if stage == "connection":
        return "transient"
    if stage == "auth":
        return "auth"
    if enhanced == "5.4.5":
        return "quota"
    # Some servers refuse a sender only when they see the first recipient.
    if stage == "recipient" and not re.fullmatch(r"5\.(?:7\.[0-9]+|1\.[78])", enhanced):
        return "rejected"
    return "unsuitable"


def _classify_gmail(reply: SmtpReply) -> Outcome | None:
    """<https://knowledge.workspace.google.com/admin/support/troubleshooting/gmail-smtp-errors-and-codes>"""

    def says(*words: str) -> bool:
        return any(word in reply.text for word in words)

    match reply.code, reply.enhanced:
        case (450, "4.2.1") | (454, "4.7.0"):
            return "throttled"
        case 550, "5.7.1":
            if says("Daily SMTP relay", "has been rate limited"):
                return "quota"
            return "unsuitable" if says("relay", "IP you're using", "IPv6") else "rejected"
        case 550, "5.7.0":
            return "auth" if says("suspended") else "unsuitable"
        case (552, "5.7.0") | (554, "5.6.0"):
            return "rejected"
        case 552, "5.3.4":
            return "unsuitable"
        # The conversation went wrong, not the message.
        case ((501 | 502 | 503 | 504 | 523 | 555), _):
            return "unsuitable"
    return None


_REPLY_LINE = re.compile(r"([2-5][0-9][0-9])(?:[ -](.*))?", re.DOTALL)
_ENHANCED = re.compile(r"([245]\.[0-9]{1,3}\.[0-9]{1,3})(?: +|\Z)")


def parse_reply(lines: Sequence[str]) -> SmtpReply | None:
    """The lines of one reply, without their ends. ``None`` when it is not SMTP."""
    parts = [_REPLY_LINE.fullmatch(line) for line in lines]
    code = parts[0][1] if parts and parts[0] else ""
    enhanced = ""
    texts = []
    for part in parts:
        if not part or part[1] != code:
            return None
        text = part[2] or ""
        status = _ENHANCED.match(text)
        if status and status[1][0] == code[0]:
            enhanced = enhanced or status[1]
            text = text[status.end() :]
        texts.append(text)
    return SmtpReply(int(code), enhanced, "\n".join(texts).strip(SPACE), tuple(texts)) if code else None


# One session ---------------------------------------------------------------------------


class _Refusal(Exception):
    def __init__(self, outcome: Outcome, reason: str) -> None:
        super().__init__(reason)
        self.outcome: Outcome = outcome


class _Session:
    def __init__(self, provider: str, server: Server, deadline: Deadline) -> None:
        self._provider = provider
        self._server = server
        self._deadline = deadline
        self._connection: Connection
        # Received and not read.
        self._input = b""
        self._is_broken = False
        # Keywords of the last EHLO in upper case, with their parameters.
        self.extensions: dict[str, str] = {}

    def open(self) -> None:
        server = self._server
        self._connection = connect(server.host, server.port, tls=server.security == "tls", deadline=self._deadline)
        try:
            self.check("connection", self.reply(_REPLY_TIMEOUT), 220)
            self._hello()
            if server.security == "starttls":
                self._start_tls()
            if server.username is not None:
                self._sign_in()
        except BaseException:
            self.close()
            raise

    def close(self, *, in_data: bool = False) -> None:
        """Says goodbye and does not wait for the answer, which changes nothing. Inside of a message there is none."""
        try:
            if not (self._is_broken or in_data):
                self._connection.send(b"QUIT\r\n", Deadline(_QUIT_TIMEOUT))
        except OSError:
            pass
        finally:
            self._connection.close()

    def _fail(self, reason: str) -> OSError:
        self._is_broken = True
        return OSError(reason)

    def send(self, data: bytes | memoryview) -> None:
        try:
            self._connection.send(data, self._deadline)
        except OSError:
            self._is_broken = True
            raise

    def send_content(self, data: bytes) -> SmtpReply | None:
        """Gives the reply of a server that does not wait for the end, while it is certain that it has not taken it."""
        try:
            received = self._connection.send_until_answered(data, self._deadline)
        except OSError:
            # The server may have said why. Without a reply this fails as well.
            received = b""
        if received is None:
            return None
        self._input += received
        return self.reply(_REPLY_TIMEOUT)

    def _is_disturbed(self) -> bool:
        """Whether the server has said something, or is gone, while nothing was asked."""
        if not self._input:
            try:
                received = self._connection.receive_now()
            except OSError:
                return True
            if received is None:
                return False
            self._input = received
        return True

    def reply(self, timeout: float | None = None) -> SmtpReply:
        """The next complete reply."""
        deadline = self._deadline if timeout is None else self._deadline.within(timeout)
        lines: list[str] = []
        size = 0
        while True:
            line = self._line(deadline)
            size += len(line)
            lines.append(line.decode(errors="replace"))
            if size > _MAX_REPLY or not re.match(rb"[0-9]{3}-", line):
                break
        reply = parse_reply(lines) if size <= _MAX_REPLY else None
        if not reply:
            raise self._fail("the server does not speak SMTP")
        return reply

    def _line(self, deadline: Deadline) -> bytes:
        while (end := self._input.find(b"\n")) < 0 and len(self._input) <= _MAX_LINE:
            try:
                received = self._connection.receive(deadline)
            except OSError:
                self._is_broken = True
                raise
            if not received:
                raise self._fail("the connection was closed")
            self._input += received
        if not 0 <= end <= _MAX_LINE:
            raise self._fail("the server sent too long a line")
        line, self._input = self._input[:end], self._input[end + 1 :]
        return line.removesuffix(b"\r")

    def ask(self, command: str | memoryview, timeout: float = _REPLY_TIMEOUT) -> SmtpReply:
        if self._is_disturbed():
            raise self._fail("the server closed the connection or sent a reply that nobody asked for")
        self.send(f"{command}\r\n".encode("ascii") if isinstance(command, str) else command)
        return self.reply(timeout)

    def expect(self, stage: Stage, command: str | memoryview, code: int) -> SmtpReply:
        """A command that goes on only with this code."""
        return self.check(stage, self.ask(command), code)

    def check(self, stage: Stage, reply: SmtpReply, code: int) -> SmtpReply:
        if reply.code == code:
            return reply
        if reply.code < 400:
            raise OSError(f"unexpected reply: {reply}")
        raise _Refusal(classify(self._provider, stage, reply), str(reply))

    def _hello(self) -> None:
        # The address literal gives the name of this machine to nobody.
        reply = self.expect("connection", "EHLO [127.0.0.1]", 250)
        self.extensions = {}
        for line in reply.lines[1:]:
            keyword, *parameters = re.split("[ =]", line.strip())
            self.extensions[keyword.upper()] = " ".join(parameters).upper()

    def _start_tls(self) -> None:
        if "STARTTLS" not in self.extensions:
            raise OSError("the server does not offer STARTTLS")
        self.expect("connection", "STARTTLS", 220)
        # What follows in plain text would be read as if it came from inside TLS.
        if self._is_disturbed():
            raise self._fail("the server sent text after STARTTLS")
        try:
            self._connection.secure(self._server.host, self._deadline.within(_REPLY_TIMEOUT))
        except OSError:
            self._is_broken = True
            raise
        self._hello()

    def _sign_in(self) -> None:
        server = self._server
        offered = self.extensions.get("AUTH", "").split()
        if "PLAIN" in offered:
            self.expect("auth", _credentials(b"AUTH PLAIN ", f"\0{server.username}\0{server.password}"), 235)
        elif "LOGIN" in offered:
            self.expect("auth", "AUTH LOGIN", 334)
            self.expect("auth", _credentials(b"", f"{server.username}"), 334)
            self.expect("auth", _credentials(b"", f"{server.password}"), 235)
        else:
            raise _Refusal("auth", "the server offers neither AUTH PLAIN nor AUTH LOGIN")


def _credentials(start: bytes, text: str) -> memoryview:
    """A command that tools which show the variables of each frame do not show."""
    return memoryview(start + base64.b64encode(text.encode()) + b"\r\n")


def send_smtp(
    provider: str,
    server: Server,
    sender: str,
    recipients: Sequence[str],
    mime: bytes,
    deadline: Deadline,
    on_hand_over: Callable[[], object] = lambda: None,
) -> Reply:
    """``mime`` has CRLF line ends, also the last. ``on_hand_over`` is called just before the final dot."""
    session = _Session(provider, server, deadline)
    try:
        session.open()
    except _Refusal as refusal:
        return Reply(refusal.outcome, str(refusal))
    except OSError as error:
        return Reply("transient", str(error))
    in_data = is_handed_over = False
    try:
        largest = session.extensions.get("SIZE", "")
        if largest.isdecimal() and 0 < int(largest) < len(mime):
            return Reply("unsuitable", f"the message is larger than the {largest} bytes that the server takes")
        size = f" SIZE={len(mime)}" if "SIZE" in session.extensions else ""
        session.expect("message", f"MAIL FROM:<{sender}>{size}", 250)
        rejected = _recipients(provider, session, recipients)
        if isinstance(rejected, Reply):
            return rejected
        session.expect("message", "DATA", 354)
        in_data = True
        content = mime.replace(b"\r\n.", b"\r\n..")
        if early := session.send_content(b"." + content if content.startswith(b".") else content):
            session.check("message", early, 0)
        deadline.left()
        is_handed_over = True
        on_hand_over()
        session.send(b".\r\n")
        reply = session.reply()
        in_data = False
        if reply.code < 300:
            return Reply("accepted", rejected=rejected)
        if reply.code < 400:
            return Reply("unclear", f"unexpected reply: {reply}")
        return Reply(classify(provider, "message", reply), str(reply))
    except _Refusal as refusal:
        return Reply(refusal.outcome, str(refusal))
    except OSError as error:
        return Reply("unclear" if is_handed_over else "transient", str(error))
    finally:
        session.close(in_data=in_data)


# Which refusal of a recipient decides when there are several. All others end the conversation at once.
_WEIGHT: dict[Outcome, int] = {"rejected": 1, "deferred": 2, "unsuitable": 3}


def _recipients(provider: str, session: _Session, addresses: Sequence[str]) -> tuple[Rejection, ...] | Reply:
    """Those that the server refused while it took others, or why nobody gets the message."""

    def nobody(outcome: Outcome, reason: str) -> Reply:
        with suppress(OSError):
            session.ask("RSET", _QUIT_TIMEOUT)
        return Reply(outcome, reason)

    refused: list[tuple[Outcome, Rejection]] = []
    for address in addresses:
        reply = session.ask(f"RCPT TO:<{address}>")
        if reply.code < 300:
            continue
        if reply.code < 400:
            raise OSError(f"unexpected reply: {reply}")
        outcome = classify(provider, "recipient", reply)
        if outcome not in _WEIGHT or reply.is_too_many:
            return nobody(outcome, str(reply))
        refused.append((outcome, Rejection(address, str(reply))))
    if len(refused) < len(addresses):
        # A deferred one may get the message later or from elsewhere, and then all get it.
        for outcome, one in refused:
            if outcome == "deferred":
                return nobody(outcome, one.reason)
        return tuple(one for _, one in refused)
    outcome, first = max(refused, key=lambda one: _WEIGHT[one[0]])
    return nobody(outcome, first.reason)


def verify_smtp(provider: str, server: Server, deadline: Deadline) -> tuple[bool, str]:
    """Signs in and sends nothing."""
    session = _Session(provider, server, deadline)
    try:
        session.open()
    except (_Refusal, OSError) as error:
        return False, str(error)
    session.close()
    return True, ""

from __future__ import annotations

import base64
import re
import socket
import time
from pathlib import Path
from typing import Any

import pytest
from support import (
    BREVO_OK,
    MESSAGE,
    Certificate,
    Last,
    Recorder,
    Say,
    Seen,
    Servers,
    SmtpSay,
    Vendor,
    brevo,
    certificate,
    smtp,
    when,
)
from test_send import client, fails, outcomes, seconds_until

from mailculvert import Mailculvert, _net
from mailculvert._net import Deadline
from mailculvert._smtp import Server, send_smtp

PLAIN = "AUTH PLAIN " + base64.b64encode(b"\0user\0canary-password").decode()
TWO = {**MESSAGE, "to": ["b@example.net", "c@example.net"]}


def alone(port: int, **more: Any) -> Mailculvert:
    return client(smtp(port, **more), timeout=1.5)


def with_second(servers: Servers, port: int, **more: Any) -> tuple[Vendor, Mailculvert]:
    """With a second account over HTTP, which must get the message or must not."""
    second = servers.vendor(BREVO_OK)
    return second, client(smtp(port, name="first", **more), brevo(second.url, name="second"), timeout=3)


def test_the_whole_conversation_and_what_the_message_holds(servers: Servers) -> None:
    server = servers.mail()
    result = alone(server.port).send(**TWO, bcc="hidden@example.net")
    assert server.has_quit.wait(5)
    ehlo, auth, mail, *rest = server.commands
    [body] = server.bodies
    assert (ehlo, auth) == ("EHLO [127.0.0.1]", PLAIN)
    assert mail == f"MAIL FROM:<shop@example.com> SIZE={len(body)}"
    assert rest == [
        "RCPT TO:<b@example.net>",
        "RCPT TO:<c@example.net>",
        "RCPT TO:<hidden@example.net>",
        "DATA",
        "DOT",
        "QUIT",
    ]
    assert f"\r\nMessage-ID: <{result.id}@example.com>\r\n".encode() in body
    assert b"hidden" not in body
    assert (result.account, result.message_id, result.rejected) == ("smtp:user@127.0.0.1", None, ())


def test_auth_login_is_used_when_plain_is_not_offered_and_no_sign_in_without_a_user(servers: Servers) -> None:
    server = servers.mail(extensions=("AUTH LOGIN",))
    alone(server.port).send(**MESSAGE)
    assert server.commands[1:5] == [
        "AUTH LOGIN",
        "dXNlcg==",
        "Y2FuYXJ5LXBhc3N3b3Jk",
        "MAIL FROM:<shop@example.com>",
    ]
    server = servers.mail(extensions=())
    alone(server.port, username=None, password=None).send(**MESSAGE)
    assert not any(command.startswith("AUTH") for command in server.commands)


def test_dots_at_the_begin_of_a_line_are_doubled(servers: Servers) -> None:
    server = servers.mail()
    account = Server("127.0.0.1", server.port, "none")
    mime = b".a\r\n\r\n.\r\n..\r\nb.\r\n"
    assert send_smtp("smtp", account, "a@example.com", ["b@example.net"], mime, Deadline(5)).outcome == "accepted"
    assert server.bodies == [b"..a\r\n\r\n..\r\n...\r\nb.\r\n"]


def test_one_refused_recipient_does_not_stop_the_others(servers: Servers) -> None:
    server = servers.mail(when("RCPT TO:<c", "550 5.1.1 <c@example.net> does not exist"))
    result = alone(server.port).send(**TWO)
    assert result.accepted == ("b@example.net",)
    [rejection] = result.rejected
    assert (rejection.address, rejection.reason) == ("c@example.net", "550 5.1.1 <address> does not exist")
    assert len(server.bodies) == 1


REFUSALS: dict[str, tuple[str, SmtpSay, bool, bool]] = {
    # Who refuses with what; whether the second account gets it; whether there was a RSET.
    "every recipient refused": ("RCPT", "550 5.1.1 no", False, True),
    "every recipient refused because of the sender": ("RCPT", "553 5.7.1 not yours", True, True),
    "one recipient later": ("RCPT TO:<c", "450 4.2.1 later", True, True),
    "too many recipients": ("RCPT TO:<c", "550 5.5.3 too many", True, True),
    "too many recipients, old": ("RCPT TO:<c", "552 too many", True, True),
    "the daily limit at a recipient": ("RCPT TO:<c", "550 5.4.5 limit", True, True),
    "a wrong password": ("AUTH", "535-5.7.8 wrong\r\n535 5.7.8 password", True, False),
    "a refused sender": ("MAIL", "550 5.7.1 not yours", True, False),
    "a refused message": ("DOT", "554 5.7.1 looks bad", True, False),
    "a temporary problem at the end": ("DOT", "451 4.3.0 later", True, False),
    "a greeting that refuses": ("GREETING", "554 no", True, False),
    "a server that closes before the message": ("DATA", "close", True, False),
    "a server that says nonsense": ("MAIL", "hello", True, False),
    "a reply whose codes differ": ("MAIL", "250-a\r\n550 b", True, False),
    "a reply line without an end": ("MAIL", "250 " + "x" * 5000, True, False),
    "a reply without an end": ("MAIL", "250-x\r\n" * 20_000, True, False),
    "a reply that nobody asked for": ("MAIL", "250 ok\r\n250 ok", True, False),
    "another success code than the one that belongs here": ("DATA", "250 what", True, False),
}


@pytest.mark.parametrize(("start", "say", "is_second", "is_reset"), REFUSALS.values(), ids=REFUSALS)
def test_nobody_gets_the_message_twice_or_never(
    start: str, say: SmtpSay, is_second: bool, is_reset: bool, servers: Servers
) -> None:
    server = servers.mail(when(start, say))
    second, mailculvert = with_second(servers, server.port)
    if is_second:
        assert mailculvert.send(**TWO).account == "second"
    else:
        with fails("rejected"):
            mailculvert.send(**TWO)
    assert len(second.requests) == is_second
    assert len(server.bodies) == (start == "DOT")
    assert ("RSET" in server.commands) == is_reset
    assert "canary" not in mailculvert.usage()[0].blocked_reason


def test_a_recipient_that_is_refused_for_now_does_not_stop_the_account(servers: Servers) -> None:
    server = servers.mail(when("RCPT TO:<typo", "450 4.1.2 Domain not found"))
    events = Recorder()
    mailculvert = client(smtp(server.port, limits=[{"max": 9, "per": "day"}]), on_event=events)
    with fails("unavailable", r"deferred: 450 4\.1\.2 Domain not found") as caught:
        mailculvert.send(**{**MESSAGE, "to": ["typo@example.net", "b@example.net"]})
    assert [one.outcome for one in caught.value.attempts] == ["deferred"]
    assert seconds_until(caught.value.retry_at) == pytest.approx(300, abs=5)
    assert events.types == ["attempt_failed", "failed"]
    [usage] = mailculvert.usage()
    assert (usage.blocked_until, usage.limits[0].used) == (None, 0)
    assert mailculvert.send(**MESSAGE).accepted == ("b@example.net",)


def test_an_account_that_refused_for_now_is_not_asked_again_while_another_is_waited_for(servers: Servers) -> None:
    def answer(_: Seen, index: int) -> Say:
        return BREVO_OK if index else Say(429, headers={"retry-after": "1"})

    server = servers.mail(when("RCPT", "451 4.7.1 Greylisted"))
    mailculvert = client(smtp(server.port), brevo(servers.vendor(answer).url))
    assert mailculvert.send(**MESSAGE).account == "brevo"
    assert sum(command.startswith("MAIL") for command in server.commands) == 1


def test_why_a_server_breaks_off_in_the_middle_of_a_message_is_not_lost(servers: Servers) -> None:
    server = servers.mail(when("DATA", Last("354 go\r\n552 5.3.4 Message too big")), extensions=())
    mailculvert = client(smtp(server.port, username=None, password=None))
    with fails("rejected", r"552 5\.3\.4 Message too big"):
        mailculvert.send(**MESSAGE, attachments=[{"filename": "a", "content": bytes(20_000_000)}])
    assert mailculvert.usage()[0].blocked_until is None


def test_a_refusal_in_the_middle_of_a_message_may_come_in_pieces(servers: Servers) -> None:
    def converse(connection: socket.socket) -> None:
        for reply in (b"220 a", b"250 a", b"250 a", b"250 a", b"354 a"):
            connection.sendall(reply + b"\r\n")
            connection.recv(65536)
        connection.sendall(b"552-5.3.4 Mess")
        servers.wait(0.3)
        connection.sendall(b"age too\r\n552 5.3.4 big\r\n")
        while connection.recv(65536):
            pass

    mailculvert = client(smtp(servers.raw(converse), username=None, password=None))
    with fails("rejected", r"552 5\.3\.4 Message too big"):
        mailculvert.send(**MESSAGE, attachments=[{"filename": "a", "content": bytes(20_000_000)}])


def test_a_message_whose_time_is_over_before_the_final_dot_was_not_handed_over(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = _net.Connection.send_until_answered

    def slow(self: _net.Connection, data: bytes, deadline: Deadline) -> bytes | None:
        answer = send(self, data, deadline)
        servers.wait(0.6)
        return answer

    monkeypatch.setattr(_net.Connection, "send_until_answered", slow)
    server = servers.mail()
    mailculvert = client(smtp(server.port), timeout=0.5)
    with fails("unavailable") as caught:
        mailculvert.send(**MESSAGE)
    assert outcomes(caught.value) == ["smtp:user@127.0.0.1 transient"]
    assert not server.bodies


def test_a_server_that_refuses_in_the_middle_of_a_message_and_reads_no_more_is_heard(servers: Servers) -> None:
    def converse(connection: socket.socket) -> None:
        for reply in (b"220 a", b"250 a", b"250 a", b"250 a", b"354 a"):
            connection.sendall(reply + b"\r\n")
            connection.recv(1000)
        connection.sendall(b"552 5.3.4 Message too big\r\n")
        servers.wait(30)

    mailculvert = client(smtp(servers.raw(converse), username=None, password=None), timeout=5)
    with fails("rejected", "Message too big"):
        mailculvert.send(**MESSAGE, attachments=[{"filename": "a", "content": bytes(20_000_000)}])


def test_an_answer_to_ehlo_may_begin_with_an_empty_line(servers: Servers) -> None:
    server = servers.mail(when("EHLO", "250-\r\n250-AUTH PLAIN\r\n250 SIZE 1000000"))
    alone(server.port).send(**MESSAGE)
    assert server.commands[1] == PLAIN


def test_an_account_that_hangs_until_the_time_is_over_makes_room_for_the_next_one(servers: Servers) -> None:
    server, second = servers.mail(when("GREETING", "hang")), servers.vendor(BREVO_OK)
    first = smtp(server.port, name="first", limits=[{"max": 9, "per": "day"}])
    mailculvert = client(first, brevo(second.url, name="second"), timeout=0.3)
    with fails("unavailable"):
        mailculvert.send(**MESSAGE)
    assert mailculvert.usage()[0].limits[0].used == 0
    assert mailculvert.send(**MESSAGE).account == "second"


@pytest.mark.parametrize("stage", ["GREETING", "DOT"])
def test_a_server_that_replies_byte_by_byte_does_not_stretch_the_time(stage: str, servers: Servers) -> None:
    def converse(connection: socket.socket) -> None:
        if stage == "DOT":
            for reply in (b"220 a", b"250 a", b"250 a", b"250 a", b"354 a"):
                connection.sendall(reply + b"\r\n")
                content = connection.recv(65536)
            # The dot comes by itself. An answer before it would mean that the message was not handed over.
            while not content.endswith(b"\r\n.\r\n"):
                more = connection.recv(65536)
                assert more, "closed before the dot"
                content += more
        connection.sendall(b"220-")
        while True:
            connection.sendall(b"x")
            servers.wait(0.05)

    started = time.monotonic()
    with fails("unknown" if stage == "DOT" else "unavailable"):
        client(smtp(servers.raw(converse), username=None, password=None), timeout=0.6).send(**MESSAGE)
    assert 0.5 < time.monotonic() - started < 1.5


@pytest.mark.parametrize("say", ["close", "hang", "hello", "354 more"])
def test_after_the_final_dot_nothing_is_sent_again(say: str, servers: Servers) -> None:
    server = servers.mail(when("DOT", say))
    second, mailculvert = with_second(servers, server.port)
    with fails("unknown"):
        mailculvert.send(**MESSAGE)
    assert (len(server.bodies), len(second.requests)) == (1, 0)


@pytest.mark.parametrize("say", ["close", "hang", "500 no"])
def test_a_goodbye_that_fails_changes_nothing(say: str, servers: Servers) -> None:
    server = servers.mail(when("QUIT", say))
    started = time.monotonic()
    assert alone(server.port).send(**MESSAGE).accepted == ("b@example.net",)
    assert time.monotonic() - started < 1


def test_a_message_over_the_limit_of_the_server_goes_to_another_account(servers: Servers) -> None:
    server = servers.mail(extensions=("SIZE 100",))
    _, mailculvert = with_second(servers, server.port, username=None, password=None)
    assert outcomes(mailculvert.send(**MESSAGE)) == ["first unsuitable", "second accepted"]
    assert not any(command.startswith("MAIL") for command in server.commands)


def test_a_server_without_a_way_to_sign_in_gets_no_message(servers: Servers) -> None:
    server = servers.mail(extensions=("AUTH CRAM-MD5",))
    with fails("unavailable", "auth: the server offers neither"):
        alone(server.port).send(**MESSAGE)
    assert server.has_quit.wait(5)
    assert server.commands == ["EHLO [127.0.0.1]", "QUIT"]


@pytest.mark.parametrize(
    "more",
    [
        {"subject": "a\r\nBcc: x@example.org"},
        {"to": "b@example.net>\r\nRCPT TO:<x@example.org"},
        {"to": {"name": "a\nBcc: x@example.org", "address": "b@example.net"}},
        {"headers": {"X-A": "a\r\nBcc: x@example.org"}},
        {"headers": {"X-A: a\r\nBcc": "x@example.org"}},
        {"headers": {"X-A\n": "a"}},
        {"headers": {"Bcc": "x@example.org"}},
        {"from_": "shop@example.com\n"},
        {"attachments": [{"filename": 'a"\r\nX: y', "content": ""}]},
        {"attachments": [{"filename": "a", "content": "", "content_type": "a/b\r\nX: y"}]},
        {"attachments": [{"filename": "a", "content": "", "content_type": "a/b\n"}]},
        {"attachments": [{"filename": "a", "content": "", "content_id": "a>\r\nX: y"}]},
        {"idempotency_key": "k\n"},
    ],
    ids=repr,
)
def test_what_could_add_a_line_is_refused(more: dict[str, Any], servers: Servers) -> None:
    server = servers.mail()
    with fails("invalid_message"):
        alone(server.port).send(**{**MESSAGE, **more})
    assert not server.commands


# TLS -----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Certificate]:
    root = tmp_path_factory.mktemp("tls")
    return {
        "good": certificate(root / "good", "localhost"),
        "stranger": certificate(root / "stranger", "other.example"),
        "unknown": certificate(root / "unknown", "localhost"),
    }


@pytest.fixture
def trusted(certificates: dict[str, Certificate], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The system trusts the first two."""
    bundle = tmp_path / "ca.pem"
    bundle.write_text(certificates["good"].cert.read_text() + certificates["stranger"].cert.read_text())
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    _net.tls_context.cache_clear()
    monkeypatch.setattr(_net, "tls_context", _net.tls_context.__wrapped__)


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_tls_from_the_start_and_starttls(host: str, certificates: dict[str, Certificate], servers: Servers) -> None:
    hello = "EHLO [127.0.0.1]"
    server = servers.mail(security="tls", tls=certificates["good"])
    alone(server.port, security="tls", host=host).send(**MESSAGE)
    assert server.commands[:2] == [hello, PLAIN]
    assert len(server.bodies) == 1
    server = servers.mail(security="starttls", tls=certificates["good"])
    alone(server.port, security="starttls", host=host).send(**MESSAGE)
    assert server.commands[:4] == [hello, "STARTTLS", hello, PLAIN]
    assert len(server.bodies) == 1
    vendor = servers.vendor(BREVO_OK, certificates["good"])
    client(brevo(vendor.url.replace("127.0.0.1", host))).send(**MESSAGE)


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize(("bad", "reason"), [("stranger", "(?i)mismatch"), ("unknown", "(?i)self.signed")])
def test_a_wrong_certificate_gets_neither_the_password_nor_the_message(
    bad: str, reason: str, certificates: dict[str, Certificate], servers: Servers
) -> None:
    for security in ("tls", "starttls"):
        server = servers.mail(security=security, tls=certificates[bad])
        with fails("unavailable", reason):
            alone(server.port, security=security, host="localhost").send(**MESSAGE)
        assert not [command for command in server.commands if re.match("AUTH|MAIL", command)]
    vendor = servers.vendor(BREVO_OK, certificates[bad])
    with fails("unavailable", reason):
        client(brevo(vendor.url.replace("127.0.0.1", "localhost")), timeout=1).send(**MESSAGE)
    assert not vendor.requests


@pytest.mark.usefixtures("trusted")
def test_a_server_that_begins_tls_and_goes_silent_does_not_stretch_the_time(servers: Servers) -> None:
    def converse(connection: socket.socket) -> None:
        servers.wait(30)

    started = time.monotonic()
    with fails("unavailable"):
        client(brevo(f"https://127.0.0.1:{servers.raw(converse)}"), timeout=0.4).send(**MESSAGE)
    assert time.monotonic() - started < 1.2


def test_without_starttls_or_with_text_injected_behind_it_nothing_is_sent(
    certificates: dict[str, Certificate], servers: Servers
) -> None:
    server = servers.mail()
    with fails("unavailable", "does not offer STARTTLS"):
        alone(server.port, security="starttls").send(**MESSAGE)
    assert not [command for command in server.commands if not re.match("EHLO|QUIT", command)]
    script = when("STARTTLS", "220 go\r\n250 injected")
    server = servers.mail(script, security="starttls", tls=certificates["good"])
    with fails("unavailable", "text after STARTTLS"):
        alone(server.port, security="starttls").send(**MESSAGE)
    assert not [command for command in server.commands if command.startswith("AUTH")]


def test_verify_signs_in_and_says_goodbye(servers: Servers) -> None:
    good, bad = servers.mail(), servers.mail(when("AUTH", "535 5.7.8 canary-password is wrong"))
    [result] = alone(good.port, name="a").verify()
    assert (result.account, result.ok, result.reason) == ("a", True, "")
    [result] = alone(bad.port, name="a").verify()
    assert (result.ok, result.reason) == (False, "535 5.7.8 *** is wrong")
    assert good.has_quit.wait(5)
    assert good.commands == ["EHLO [127.0.0.1]", PLAIN, "QUIT"]

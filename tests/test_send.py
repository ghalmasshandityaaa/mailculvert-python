from __future__ import annotations

import asyncio
import base64
import json
import os
import pickle
import signal
import socket
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from types import FrameType
from typing import Any

import pytest
from support import (
    BREVO_OK,
    MESSAGE,
    Do,
    Recorder,
    Say,
    Seen,
    Servers,
    brevo,
    certificate,
    closed_port,
    resend,
    smtp,
    when,
)

from mailculvert import ErrorCode, Mailculvert, MailculvertError, MemoryStore, Message, Result, Store, _http, _net
from mailculvert._http import Answer
from mailculvert._providers import PROVIDERS


def client(*accounts: Any, **options: Any) -> Mailculvert:
    return Mailculvert(accounts, **{"store": MemoryStore(), **options})


@contextmanager
def fails(code: ErrorCode, match: str | None = None) -> Iterator[pytest.ExceptionInfo[MailculvertError]]:
    with pytest.raises(MailculvertError, match=match) as caught:
        yield caught
    assert caught.value.code == code, caught.value
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def outcomes(of: Result | MailculvertError) -> list[str]:
    return [f"{one.account} {one.outcome}" for one in of.attempts]


def used(mailculvert: Mailculvert, account: int = 0) -> int:
    return mailculvert.usage()[account].limits[0].used


def seconds_until(moment: datetime | None) -> float:
    assert moment
    assert moment.tzinfo is UTC
    return moment.timestamp() - time.time()


def in_turn(*answers: Do) -> Callable[[Seen, int], Do]:
    return lambda _, index: answers[index]


def test_a_message_is_sent_and_the_result_says_how(servers: Servers) -> None:
    server, events = servers.vendor(BREVO_OK), Recorder()
    mailculvert = client(brevo(server.url), on_event=events)
    result = mailculvert.send(
        to=["b@example.net", "Cees <c@example.net>"], bcc="B@EXAMPLE.net", subject="Hello", text="Hi"
    )
    assert len(result.id) == 36
    assert result == Result(
        id=result.id,
        account="brevo",
        provider="brevo",
        message_id="1@relay",
        accepted=("b@example.net", "c@example.net", "B@EXAMPLE.net"),
        rejected=(),
        attempts=result.attempts,
        duplicate=False,
    )
    assert outcomes(result) == ["brevo accepted"]
    assert result.attempts[0].at.tzinfo is UTC
    assert events.types == ["sent"]
    assert events[0].id == result.id
    [request] = server.requests
    assert request.headers["connection"] == "close"


FAILURES: dict[str, tuple[Do, str, bool]] = {
    "quota": (Say(402, '{"code":"not_enough_credits"}'), "quota", True),
    "throttle": (Say(429, headers={"retry-after": "120"}), "throttled", True),
    "auth": (Say(401), "auth", True),
    "503": (Say(503), "transient", True),
    "a redirect": (Say(307, headers={"location": "http://127.0.0.1:1/"}), "transient", True),
    "an unknown sender": (
        Say(400, '{"code":"invalid_parameter","message":"sender is not valid"}'),
        "unsuitable",
        False,
    ),
}


@pytest.mark.parametrize(("answer", "outcome", "blocks"), FAILURES.values(), ids=FAILURES)
def test_the_next_account_takes_over(answer: Do, outcome: str, blocks: bool, servers: Servers) -> None:
    first, second, events = servers.vendor(answer), servers.vendor(BREVO_OK), Recorder()
    mailculvert = client(brevo(first.url, name="first"), brevo(second.url, name="second"), on_event=events)
    assert outcomes(mailculvert.send(**MESSAGE)) == [f"first {outcome}", "second accepted"]
    assert events.types == ["attempt_failed", *(["account_blocked"] if blocks else []), "sent"]
    mailculvert.send(**MESSAGE)
    assert len(first.requests) == (1 if blocks else 2), "a blocked account is left alone"
    usage = mailculvert.usage()[0]
    assert usage.limits[0].used == 0, "the reservation was given back"
    assert (usage.blocked_until is not None) == blocks
    assert usage.blocked_reason.startswith(outcome) == blocks


def test_the_next_account_takes_over_when_nobody_listens_at_the_first(servers: Servers) -> None:
    second = servers.vendor(BREVO_OK)
    result = client(brevo(f"http://127.0.0.1:{closed_port()}", name="first"), brevo(second.url)).send(**MESSAGE)
    assert outcomes(result) == ["first transient", "brevo accepted"]
    assert "refused" in result.attempts[0].reason


def test_a_connection_that_ends_before_the_request_makes_room_for_the_next_account(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = _net.connect

    def slow(*arguments: Any, **options: Any) -> _net.Connection:
        connection = connect(*arguments, **options)
        time.sleep(0.2)
        return connection

    monkeypatch.setattr(_http, "connect", slow)
    first, second = servers.raw(lambda _: None), servers.vendor(BREVO_OK)
    result = client(brevo(f"http://127.0.0.1:{first}", name="first"), brevo(second.url)).send(**MESSAGE)
    assert outcomes(result) == ["first transient", "brevo accepted"]


@pytest.mark.parametrize("answer", ["lose", Say(500), Say(502), Say(201, "<html>")], ids=str)
def test_an_unclear_answer_sends_nothing_a_second_time(answer: Do, servers: Servers) -> None:
    first, second, events = servers.vendor(answer), servers.vendor(BREVO_OK), Recorder()
    mailculvert = client(brevo(first.url), brevo(second.url, name="second"), on_event=events)
    with fails("unknown") as caught:
        mailculvert.send(**MESSAGE)
    assert outcomes(caught.value) == ["brevo unclear"]
    assert (len(first.requests), len(second.requests)) == (1, 0)
    assert used(mailculvert) == 1, "it may have been sent, so it counts"
    assert events.types == ["attempt_failed", "failed"]


def test_an_answer_that_does_not_come_in_time_is_unclear(servers: Servers) -> None:
    server = servers.vendor("hang")
    with fails("unknown"):
        client(brevo(server.url), timeout=0.3).send(**MESSAGE)
    assert len(server.requests) == 1


BROKEN = [
    ('HTTP/1.1 201 Created\r\nContent-Length: 99\r\n\r\n{"messageId":"<1@relay>"}', "unclear"),
    ('HTTP/1.1 201 Created\r\n\r\n{"messageId":"<1@relay>"}' + " " * 300_000, "unclear"),
    ('HTTP/1.1 201 Created\r\nTransfer-Encoding: chunked\r\n\r\n19\r\n{"messageId":"<1@relay>"}', "unclear"),
    ("HTTP/1.1 401 Unauthorized\r\nContent-Length: 99\r\n\r\n{", "auth"),
    ("HTTP/1.1 201 Cre", "unclear"),
    ("HTTP/1.1 201 Created\r\n" + "a: b\r\n" * 200_000, "unclear"),
    ("SSH-2.0-OpenSSH\r\n", "unclear"),
    ("", "unclear"),
]


@pytest.mark.parametrize(("text", "outcome"), BROKEN, ids=range(len(BROKEN)))
def test_of_an_answer_that_breaks_off_or_never_ends_only_the_status_counts(
    text: str, outcome: str, servers: Servers
) -> None:
    def converse(connection: socket.socket) -> None:
        connection.recv(65536)
        connection.sendall(text.encode())

    with pytest.raises(MailculvertError) as caught:
        client(brevo(f"http://127.0.0.1:{servers.raw(converse)}")).send(**MESSAGE)
    assert outcomes(caught.value) == [f"brevo {outcome}"]


@pytest.mark.parametrize("ends", [True, False], ids=["and closes", "and reads no more"])
@pytest.mark.parametrize("is_tls", [False, True])
def test_a_vendor_that_refuses_before_it_has_the_whole_body_is_heard(
    ends: bool, is_tls: bool, servers: Servers, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = certificate(tmp_path / "tls", "localhost")
    monkeypatch.setenv("SSL_CERT_FILE", str(made.cert))
    monkeypatch.setattr(_net, "tls_context", _net.tls_context.__wrapped__)

    def converse(connection: socket.socket) -> None:
        with made.context().wrap_socket(connection, server_side=True) if is_tls else connection as secured:
            secured.recv(1000)
            secured.sendall(b"HTTP/1.1 401 Unau")
            servers.wait(0.1)
            secured.sendall(b"thorized\r\nContent-Length: 0\r\n\r\n")
            servers.wait(0.2 if ends else 30)

    url = f"{'https' if is_tls else 'http'}://127.0.0.1:{servers.raw(converse)}"
    started = time.monotonic()
    with fails("unavailable") as caught:
        client(brevo(url)).send(**MESSAGE, attachments=[{"filename": "a.txt", "content": bytes(14_000_000)}])
    assert outcomes(caught.value) == ["brevo auth"]
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("answer", [b"201 Created", b"401 Unauthorized"], ids=bytes.decode)
def test_an_answer_that_is_only_a_first_sign_stops_nothing(answer: bytes, servers: Servers) -> None:
    bodies: list[bytes] = []

    def converse(connection: socket.socket) -> None:
        received = connection.makefile("rb")
        size = 0
        while (line := received.readline()) != b"\r\n":
            if line.lower().startswith(b"content-length:"):
                size = int(line.split(b":")[1])
        for part in (b"HTTP/1.1 100 Cont", b"inue\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </a>\r\n", b"\r\n"):
            connection.sendall(part)
            servers.wait(0.05)
        end = b"HTTP/1.1 " + answer + b'\r\nContent-Length: 25\r\n\r\n{"messageId":"<1@relay>"}'
        if answer.startswith(b"401"):
            # It reads no more.
            connection.sendall(end)
            servers.wait(30)
        bodies.append(received.read(size))
        connection.sendall(b"HTTP/1.1 102 Processing\r\n\r\nHTTP/1.1 103 Early Hints\r\nLink: </b>\r\n\r\n" + end)

    mailculvert = client(brevo(f"http://127.0.0.1:{servers.raw(converse)}"), timeout=5)
    content = os.urandom(10_000_000)
    message = {**MESSAGE, "attachments": [{"filename": "a.txt", "content": content}]}
    if answer.startswith(b"401"):
        with fails("unavailable") as caught:
            mailculvert.send(**message)
        assert outcomes(caught.value) == ["brevo auth"]
    else:
        assert mailculvert.send(**message).message_id == "1@relay"
        assert base64.b64decode(json.loads(bodies[0])["attachment"][0]["content"]) == content


def test_a_large_message_arrives_whole(servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    content = os.urandom(10_000_000)
    client(brevo(server.url)).send(**MESSAGE, attachments=[{"filename": "a.txt", "content": content}])
    [request] = server.requests
    assert base64.b64decode(json.loads(request.body)["attachment"][0]["content"]) == content


@pytest.mark.parametrize("start", ["", "HTTP/1.1 201 Created\r\n", "HTTP/1.1 201 Created\r\n\r\n"], ids=repr)
def test_a_vendor_that_answers_byte_by_byte_does_not_stretch_the_time(start: str, servers: Servers) -> None:
    def converse(connection: socket.socket) -> None:
        connection.recv(65536)
        connection.sendall(start.encode())
        while True:
            connection.sendall(b"x")
            servers.wait(0.05)

    started = time.monotonic()
    with fails("unknown"):
        client(brevo(f"http://127.0.0.1:{servers.raw(converse)}"), timeout=0.5).send(**MESSAGE)
    assert 0.4 < time.monotonic() - started < 1.5


def test_a_name_server_that_hangs_makes_room_for_the_next_account(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, resolve = servers.vendor(BREVO_OK), socket.getaddrinfo

    def slow(host: Any, *arguments: Any, **options: Any) -> Any:
        if host == "slow.example.com":
            servers.wait(30)
        return resolve(host, *arguments, **options)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    monkeypatch.setattr(_net, "CONNECT_TIMEOUT", 0.3)
    started = time.monotonic()
    result = client(brevo("https://slow.example.com", name="slow"), brevo(server.url)).send(**MESSAGE)
    assert outcomes(result) == ["slow transient", "brevo accepted"]
    assert time.monotonic() - started < 2


def test_a_proxy_of_the_environment_is_not_used(servers: Servers, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{closed_port()}")
        monkeypatch.setenv(name.upper(), f"http://127.0.0.1:{closed_port()}")
    client(brevo(servers.vendor(BREVO_OK).url)).send(**MESSAGE)


def test_resend_gets_the_same_request_again_after_a_lost_answer(servers: Servers) -> None:
    server = servers.vendor(in_turn("lose", Say(200, '{"id":"49a3"}')))
    mailculvert = client(resend(server.url))
    result = mailculvert.send(**MESSAGE)
    assert result.message_id == "49a3"
    first, second = server.requests
    assert first.headers["idempotency-key"] == result.id
    assert first == second
    assert used(mailculvert) == 1


def test_a_refusal_of_the_repetition_does_not_settle_the_first_request(servers: Servers) -> None:
    server = servers.vendor(in_turn(Say(500), Say(401, '{"name":"missing_api_key"}'), Say(429)))
    with fails("unknown"):
        client(resend(server.url)).send(**MESSAGE)
    assert len(server.requests) == 3


def test_a_short_block_does_not_reach_the_caller(servers: Servers) -> None:
    server = servers.vendor(in_turn(Say(429, headers={"retry-after": "1"}), BREVO_OK))
    started = time.monotonic()
    assert outcomes(client(brevo(server.url)).send(**MESSAGE)) == ["brevo throttled", "brevo accepted"]
    assert time.monotonic() - started >= 0.99


def test_failures_in_a_row_make_the_block_longer_and_an_acceptance_ends_the_row(servers: Servers) -> None:
    answers = in_turn(Say(429), Say(429), BREVO_OK, Say(429), BREVO_OK)
    times: list[float] = []

    def answer(seen: Seen, index: int) -> Do:
        times.append(time.monotonic())
        return answers(seen, index)

    mailculvert = client(brevo(servers.vendor(answer).url))
    mailculvert.send(**MESSAGE)
    mailculvert.send(**MESSAGE)
    assert [round(after - before) for before, after in pairwise(times)] == [1, 2, 0, 1]


def test_a_block_that_is_too_long_to_wait_for_is_told_with_its_end(servers: Servers) -> None:
    server = servers.vendor(Say(401))
    mailculvert = client(brevo(server.url))
    for _ in range(2):
        with fails("unavailable") as caught:
            mailculvert.send(**MESSAGE)
        assert seconds_until(caught.value.retry_at) == pytest.approx(600, abs=5)
    assert len(server.requests) == 1


def test_a_block_is_not_waited_for_when_too_little_time_is_left_after_it(servers: Servers) -> None:
    server = servers.vendor(Say(429, headers={"retry-after": "1"}))
    with fails("unavailable") as caught:
        client(brevo(server.url), timeout=1.2).send(**MESSAGE)
    assert seconds_until(caught.value.retry_at) == pytest.approx(1, abs=0.2)
    assert len(server.requests) == 1


def test_an_account_gets_no_message_when_too_little_time_is_left(servers: Servers) -> None:
    def slow(_: Seen, __: int) -> Do:
        time.sleep(0.7)
        return Say(401)

    second = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(servers.vendor(slow).url), brevo(second.url, name="second"), timeout=1)
    with fails("unavailable", "second: not tried, the time was over") as caught:
        mailculvert.send(**MESSAGE)
    assert seconds_until(caught.value.retry_at) == pytest.approx(0, abs=0.2)
    assert not second.requests
    usage = mailculvert.usage()[1]
    assert (usage.limits[0].used, usage.blocked_until) == (0, None)
    assert mailculvert.send(**MESSAGE).account == "second"


def test_a_reservation_is_given_back_when_the_store_took_the_time_for_the_hand_over(servers: Servers) -> None:
    class Slow(MemoryStore):
        def save(self, key: str, value: str, expected_version: int) -> bool:
            is_saved = super().save(key, value, expected_version)
            time.sleep(0.3)
            return is_saved

    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url), store=Slow(), timeout=0.5)
    with fails("unavailable"):
        mailculvert.send(**MESSAGE)
    assert not server.requests
    assert used(mailculvert) == 0


def test_a_limit_that_is_reached_sends_nothing_and_tells_when_to_come_back(servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url, limits=[{"max": 3, "per": "24h"}]))
    two = {**MESSAGE, "to": ["a@example.net", "b@example.net"]}
    mailculvert.send(**two)
    with fails("quota_exhausted") as caught:
        mailculvert.send(**two)
    assert 24 < seconds_until(caught.value.retry_at) / 3600 <= 24.25
    mailculvert.send(**MESSAGE)
    assert len(server.requests) == 2
    [limit] = mailculvert.usage()[0].limits
    assert (limit.max, limit.per, limit.count, limit.used, limit.remaining) == (3, "24h", "recipients", 3, 0)
    assert 24 < seconds_until(limit.resets_at) / 3600 <= 24.25


def test_a_vendor_whose_allowance_is_used_up_counts_as_a_limit(servers: Servers) -> None:
    server = servers.vendor(Say(402, '{"code":"not_enough_credits"}'))
    mailculvert = client(brevo(server.url))
    for _ in range(2):
        with fails("quota_exhausted"):
            mailculvert.send(**MESSAGE)
    assert len(server.requests) == 1


def test_no_account_can_send_it(servers: Servers) -> None:
    server = servers.vendor(Say(400, '{"code":"new_code"}'))
    mailculvert = client(
        brevo(server.url),
        brevo(server.url, name="small", limits=[{"max": 1, "per": "day"}]),
        brevo(server.url, provider="mailersend"),
    )
    with fails("rejected") as caught:
        mailculvert.send(**{**MESSAGE, "to": [f"r{i}@example.net" for i in range(11)]})
    assert outcomes(caught.value) == ["brevo unsuitable", "small unsuitable", "mailersend unsuitable"]
    assert caught.value.retry_at is None
    assert len(server.requests) == 1


def test_a_message_that_is_wrong_for_everybody_stops_at_once(servers: Servers) -> None:
    first, second = servers.vendor(Say(400, '{"code":"missing_parameter"}')), servers.vendor(BREVO_OK)
    mailculvert = client(brevo(first.url), brevo(second.url, name="second"))
    with fails("rejected"):
        mailculvert.send(**MESSAGE)
    assert not second.requests
    assert used(mailculvert) == 0


@pytest.mark.parametrize("value", [None, 5, {}, ["a"]], ids=str)
def test_a_field_of_a_wrong_type_is_a_mistake_in_the_message(value: object) -> None:
    mailculvert = client(brevo("http://127.0.0.1:1"))
    for field in ("filename", "content", "content_type", "content_id"):
        attachment: Any = {"filename": "a.txt", "content": "x", field: value}
        with fails("invalid_message"):
            mailculvert.send(**MESSAGE, attachments=[attachment])
    for field in ("subject", "text", "html", "from_", "reply_to", "idempotency_key"):
        with fails("invalid_message"):
            mailculvert.send(**{**MESSAGE, field: value})
    for field in ("to", "cc", "headers", "attachments", "accounts"):
        with fails("invalid_message"):
            mailculvert.send(**{**MESSAGE, field: 5 if value in ({}, ["a"]) else value})


def test_missing_and_unknown_fields_are_mistakes_in_the_message() -> None:
    mailculvert = client(brevo("http://127.0.0.1:1"))
    cases: list[tuple[dict[str, Any], str]] = [
        ({}, '"subject"'),
        ({"subject": "s", "text": "t"}, '"to"'),
        ({"to": "a@example.net", "subject": "s"}, '"text" or "html"'),
        ({**MESSAGE, "headers": {"X-A": "1", "x-a": "2"}}, "twice"),
        ({**MESSAGE, "replyTo": "a@example.net"}, '"replyTo"'),
        ({**MESSAGE, "from": "a@example.com", "from_": "a@example.com"}, "the same field"),
    ]
    for message, says in cases:
        with fails("invalid_message", says):
            mailculvert.send(**message)


def test_from_and_accounts_choose_who_may_send(servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    mailculvert = client(
        brevo(server.url, name="shop"),
        brevo(server.url, name="all", **{"from": "x@example.org", "senders": ["@Example.COM", "one@example.net"]}),
    )

    def user(**more: Any) -> str:
        return mailculvert.send(**MESSAGE, **more).account

    assert user() == "shop"
    assert user(from_="Shop@example.com") == "all", "the part before the @ keeps its case"
    assert user(from_="shop@EXAMPLE.com") == "shop"
    assert user(from_={"name": "News", "address": "one@example.net"}) == "all"
    assert json.loads(server.requests[-1].body)["sender"] == {"name": "News", "email": "one@example.net"}
    message: Message = {"from": "one@example.net", "to": "b@example.net", "subject": "s", "html": "h"}
    assert mailculvert.send(**message).account == "all"
    assert user(accounts=["all"]) == "all"
    for wrong in (
        {"from_": "a@sub.example.com"},
        {"accounts": ["none"]},
        {"accounts": ["shop"], "from_": "one@example.net"},
    ):
        with fails("invalid_message"):
            user(**wrong)


def test_round_robin_shares_by_weight(servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url, name="a"), brevo(server.url, name="b", weight=2), strategy="round_robin")
    names = [mailculvert.send(**MESSAGE).account for _ in range(9)]
    assert names.count("b") == 6, names


def test_threads_that_share_a_client_never_exceed_a_limit(servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url, limits=[{"max": 25, "per": "day"}]))

    def send(_: int) -> str:
        try:
            return mailculvert.send(**MESSAGE).account
        except MailculvertError as error:
            return error.code

    with ThreadPoolExecutor(20) as threads:
        found = list(threads.map(send, range(40)))
    assert (found.count("brevo"), found.count("quota_exhausted")) == (25, 15)
    assert len(server.requests) == 25


# Giving up -----------------------------------------------------------------------------


def test_a_task_that_is_cancelled_leaves_a_message_that_is_counted_and_known_by_its_key(servers: Servers) -> None:
    arrived = threading.Event()

    def slow(_: Seen, __: int) -> Do:
        arrived.set()
        time.sleep(0.5)
        return BREVO_OK

    server, events = servers.vendor(slow), Recorder()
    mailculvert = client(brevo(server.url), on_event=events)

    async def give_up() -> None:
        task = asyncio.create_task(mailculvert.asend(**MESSAGE, idempotency_key="k"))
        await asyncio.to_thread(arrived.wait)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not events

    # The end of the event loop waits for the thread.
    asyncio.run(give_up())
    assert events.types == ["sent"]
    assert used(mailculvert) == 1

    async def again() -> Result:
        assert [one.limits[0].used for one in await mailculvert.ausage()] == [1]
        return await mailculvert.asend(**MESSAGE, idempotency_key="k")

    assert asyncio.run(again()).duplicate
    assert len(server.requests) == 1


class GaveUp(BaseException):
    pass


@contextmanager
def giving_up_after(seconds: float) -> Iterator[pytest.ExceptionInfo[GaveUp]]:
    """As the worker of a job system that sets a time limit with a signal."""

    def give_up(_: int, __: FrameType | None) -> None:
        raise GaveUp

    before = signal.signal(signal.SIGALRM, give_up)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        with pytest.raises(GaveUp) as caught:
            yield caught
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


needs_signals = pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="this system has no such signals")


@needs_signals
def test_an_exception_of_a_signal_handler_leaves_the_truth_in_the_store(servers: Servers) -> None:
    server = servers.vendor("hang")
    mailculvert = client(brevo(server.url))
    with giving_up_after(0.4):
        mailculvert.send(**MESSAGE, idempotency_key="k")
    assert used(mailculvert) == 1
    with fails("unknown"):
        mailculvert.send(**MESSAGE, idempotency_key="k")
    assert len(server.requests) == 1

    server = servers.vendor(in_turn(Say(429, headers={"retry-after": "2"}), BREVO_OK))
    mailculvert = client(brevo(server.url))
    with giving_up_after(0.4):
        mailculvert.send(**MESSAGE, idempotency_key="k")
    assert used(mailculvert) == 0
    assert not mailculvert.send(**MESSAGE, idempotency_key="k").duplicate


@needs_signals
@pytest.mark.parametrize("stage", ["TLS", "GREETING", "RCPT", "DOT"])
def test_an_exception_of_a_signal_handler_before_the_hand_over_frees_the_key(stage: str, servers: Servers) -> None:
    good, store, limits = servers.vendor(BREVO_OK), MemoryStore(), [{"max": 9, "per": "day"}]
    if stage == "TLS":
        hanging = brevo(f"https://127.0.0.1:{servers.raw(lambda _: servers.wait(30))}", name="a", limits=limits)
    else:
        hanging = smtp(servers.mail(when(stage, "hang")).port, name="a", limits=limits)
    with giving_up_after(0.4):
        client(hanging, store=store).send(**KEYED)
    mailculvert = client(brevo(good.url, name="a", limits=limits), store=store)
    if stage == "DOT":
        assert used(mailculvert) == 1
        with fails("unknown"):
            mailculvert.send(**KEYED)
    else:
        assert used(mailculvert) == 0
        assert not mailculvert.send(**KEYED).duplicate


# Store trouble -------------------------------------------------------------------------


class Breaking(MemoryStore):
    """Fails from the moment that ``is_broken`` is set."""

    def __init__(self, is_broken: bool = False) -> None:
        super().__init__()
        self.is_broken = is_broken

    def _check(self) -> None:
        if self.is_broken:
            raise RuntimeError("disk on fire, key xkeysib-Canary123")

    def load(self, key: str) -> tuple[str, int] | None:
        self._check()
        return super().load(key)

    def save(self, key: str, value: str, expected_version: int) -> bool:
        self._check()
        return super().save(key, value, expected_version)


def test_without_the_store_nothing_is_sent(servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url), store=Breaking(True))
    for message in (MESSAGE, KEYED):
        with fails("store", r"disk on fire, key \*\*\*$"):
            mailculvert.send(**message)
    with fails("store"):
        mailculvert.usage()
    assert not server.requests


def test_an_error_of_the_store_does_not_show_what_a_driver_puts_into_its_own() -> None:
    statement = 'UPDATE t SET value = {"accepted":["other@example.net"]}'

    class Driver(MemoryStore):
        def save(self, key: str, value: str, expected_version: int) -> bool:
            raise RuntimeError(f"Failed query: {statement}")

    events = Recorder()
    with fails("store", "Failed query: .*<address>") as caught:
        client(brevo("http://127.0.0.1:1"), store=Driver(), on_event=events).send(**MESSAGE, idempotency_key="k")
    assert events.types == ["store_error", "failed"]
    assert "other@example" not in "".join(traceback.format_exception(caught.value)) + repr(events)


def test_a_store_that_never_answers_ends_the_call_in_time(servers: Servers) -> None:
    class Hanging(MemoryStore):
        def load(self, key: str) -> None:
            servers.wait(30)

    server = servers.vendor(BREVO_OK)
    started = time.monotonic()
    with fails("store"):
        client(brevo(server.url), store=Hanging(), timeout=0.2).send(**MESSAGE)
    assert time.monotonic() - started < 1
    assert not server.requests


@contextmanager
def held(lock: Any) -> Iterator[None]:
    """By another thread."""
    with ThreadPoolExecutor(1) as other:
        other.submit(lock.acquire).result()
        try:
            yield
        finally:
            other.submit(lock.release).result()


@pytest.mark.parametrize("document", ["account/brevo", "keys/8"])
def test_a_turn_that_comes_too_late_for_a_slow_store_is_no_error_of_the_store(document: str, servers: Servers) -> None:
    class Slow(MemoryStore):
        def load(self, key: str) -> tuple[str, int] | None:
            time.sleep(0.4)
            return super().load(key)

    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url), store=Slow(), timeout=1)
    taken = threading.Event()

    def others() -> None:
        with mailculvert._locks[document]:
            taken.set()
            time.sleep(0.8)

    with ThreadPoolExecutor(1) as threads:
        threads.submit(others)
        assert taken.wait(5)
        with fails("unavailable") as caught:
            mailculvert.send(**(KEYED if document == SHARD else MESSAGE))
    assert seconds_until(caught.value.retry_at) == pytest.approx(0, abs=0.7)
    assert not server.requests


@pytest.mark.parametrize("strategy", ["priority", "round_robin"])
def test_time_that_runs_out_before_the_store_was_asked_is_no_error_of_the_store(
    strategy: str, servers: Servers
) -> None:
    refusing, server = servers.vendor(Say(400, '{"code":"new_code"}')), servers.vendor(BREVO_OK)
    accounts = (brevo(refusing.url, name="first"), brevo(server.url, name="second"))
    mailculvert = client(*accounts, timeout=0.5, strategy=strategy)
    with held(mailculvert._locks["account/second"]), fails("unavailable", "second: not tried") as caught:
        mailculvert.send(**MESSAGE)
    assert outcomes(caught.value) == (["first unsuitable"] if strategy == "priority" else [])
    assert seconds_until(caught.value.retry_at) == pytest.approx(0, abs=0.2)
    with held(mailculvert._locks[SHARD]), fails("unavailable") as caught:
        mailculvert.send(**KEYED)
    assert seconds_until(caught.value.retry_at) == pytest.approx(0, abs=0.2)
    copy = pickle.loads(pickle.dumps(caught.value))
    assert (copy.code, str(copy), copy.retry_at) == ("unavailable", str(caught.value), caught.value.retry_at)
    assert not server.requests
    mailculvert.send(**KEYED)


def test_an_error_of_the_store_in_the_middle_of_a_call_has_the_attempts_so_far(servers: Servers) -> None:
    class Half(MemoryStore):
        def load(self, key: str) -> tuple[str, int] | None:
            if key == "account/second":
                raise RuntimeError("no such luck, xkeysib-Canary123-long and xkeysib-Canary123")
            return super().load(key)

    accounts = (
        brevo(servers.vendor(Say(400, '{"code":"new_code"}')).url, name="first"),
        brevo("http://127.0.0.1:1", name="second", api_key="xkeysib-Canary123-long"),
    )
    # The longest secret of all accounts is masked first.
    with fails("store", r"no such luck, \*\*\* and \*\*\*$") as caught:
        client(*accounts, store=Half()).send(**MESSAGE)
    assert outcomes(caught.value) == ["first unsuitable"]


@pytest.mark.parametrize(("stored", "code"), [("quota: used up", "quota_exhausted"), ("auth: no", "unavailable")])
def test_a_longer_block_of_another_process_decides_what_the_caller_hears(
    stored: str, code: ErrorCode, servers: Servers
) -> None:
    store, until = MemoryStore(), time.time_ns() // 1_000_000 + 7_200_000

    def answer(_: Seen, __: int) -> Do:
        value, version = store.load("account/brevo") or ("", 0)
        document = {**json.loads(value), "blockedUntil": until, "blockedReason": stored}
        assert store.save("account/brevo", json.dumps(document), version)
        return Say(401) if stored.startswith("quota") else Say(402, '{"code":"not_enough_credits"}')

    with fails(code, stored) as caught:
        client(brevo(servers.vendor(answer).url), store=store).send(**MESSAGE)
    assert seconds_until(caught.value.retry_at) == pytest.approx(7200, abs=5)


WRONG_TYPES: list[tuple[str, int, object]] = [
    ("resend", 200, {"id": 5}),
    ("brevo", 201, {"messageId": ["x"]}),
    ("mailjet", 200, {"Messages": [{"Status": "success", "To": [{"Email": "b@example.net", "MessageID": True}]}]}),
    ("mailjet", 200, {"Messages": {"Status": "success"}}),
    ("smtp2go", 200, {"data": {"succeeded": True, "failed": False}}),
    ("smtp2go", 200, {"data": {"succeeded": 1, "failed": None}}),
    ("smtp2go", 200, {"data": {"succeeded": 1, "failed": "0"}}),
    ("smtp2go", 200, {"data": [], "succeeded": 1, "failed": 0}),
    ("postmark", 200, {"ErrorCode": False, "MessageID": "x"}),
    ("postmark", 200, {"ErrorCode": None, "MessageID": "x"}),
    ("postmark", 200, {"ErrorCode": "0", "MessageID": "x"}),
    ("mailgun", 200, {"id": {}}),
]


@pytest.mark.parametrize(("provider", "status", "body"), WRONG_TYPES, ids=str)
def test_a_field_of_a_vendor_with_a_wrong_type_is_absent_and_no_success(
    provider: str, status: int, body: object
) -> None:
    api = PROVIDERS[provider].api
    assert api
    assert api.read(Answer(status, {}, json.dumps(body)), ["b@example.net"]).outcome == "unclear"


def test_a_store_that_is_always_slower_than_others_ends_the_call_in_time(servers: Servers) -> None:
    class Late(MemoryStore):
        def save(self, key: str, value: str, expected_version: int) -> bool:
            return False

    server = servers.vendor(BREVO_OK)
    with fails("store"):
        client(brevo(server.url), store=Late(), timeout=0.2).send(**MESSAGE)
    assert not server.requests


def test_success_stays_success_when_the_store_fails_afterwards(servers: Servers) -> None:
    store, events = Breaking(), Recorder()

    def answer(_: Seen, __: int) -> Do:
        store.is_broken = True
        return BREVO_OK

    mailculvert = client(brevo(servers.vendor(answer).url), store=store, on_event=events)
    assert mailculvert.send(**MESSAGE, idempotency_key="k").message_id == "1@relay"
    assert events.types == ["sent", "store_error"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "x",
        "null",
        "[]",
        '{"v":2}',
        '{"v":1}',
        '{"v":1,"q":[[1]],"d":[],"blockedUntil":0,"blockedReason":"","failures":0}',
        '{"v":1,"q":[["1",1,1]],"d":[],"blockedUntil":0,"blockedReason":"","failures":0}',
    ],
)
def test_a_document_that_this_version_does_not_know_is_an_error_and_no_new_start(text: str, servers: Servers) -> None:
    server, store = servers.vendor(BREVO_OK), MemoryStore()
    store.save("account/brevo", text, 0)
    with fails("store"):
        client(brevo(server.url), store=store).send(**MESSAGE)
    assert store.load("account/brevo") == (text, 1)
    assert not server.requests


# Idempotency ---------------------------------------------------------------------------

KEYED = {**MESSAGE, "idempotency_key": "k"}
SHARD = "keys/8"  # SHA-256 of `k` begins with 8.


def test_a_key_sends_once_also_after_a_restart_and_gives_the_first_result(servers: Servers) -> None:
    server, store = servers.vendor(BREVO_OK), MemoryStore()

    def start() -> Mailculvert:
        return client(brevo(server.url), store=store)

    message = {**MESSAGE, "idempotency_key": "order-1"}
    first, second = start().send(**message), start().send(**message)
    assert second.duplicate
    assert (second.id, second.accepted, second.attempts) == (first.id, first.accepted, first.attempts)
    assert len(server.requests) == 1
    with fails("idempotency_conflict"):
        start().send(**{**message, "text": "other"})
    assert "order-1" not in repr(store._documents)


@pytest.mark.parametrize("breaks", [True, False], ids=["the connection breaks", "the store says it did not save"])
def test_a_claim_that_counted_does_not_stand_in_the_way_of_its_key(breaks: bool, servers: Servers) -> None:
    class Lying(MemoryStore):
        is_first = True

        def save(self, key: str, value: str, expected_version: int) -> bool:
            is_saved = super().save(key, value, expected_version)
            if not self.is_first or not key.startswith("keys/"):
                return is_saved
            self.is_first = False
            if breaks:
                raise RuntimeError("connection lost")
            return False

    server = servers.vendor(BREVO_OK)
    mailculvert = client(brevo(server.url), store=Lying())
    if breaks:
        with fails("store"):
            mailculvert.send(**KEYED)
    else:
        assert not mailculvert.send(**KEYED).duplicate
    assert mailculvert.send(**KEYED).duplicate != breaks
    assert len(server.requests) == 1


def test_a_claim_that_is_saved_after_its_call_gave_up_does_not_poison_the_key(servers: Servers) -> None:
    landed, inner = threading.Event(), MemoryStore()

    class Slow:
        is_first = True
        load = staticmethod(inner.load)

        def save(self, key: str, value: str, expected_version: int) -> bool:
            if self.is_first:
                self.is_first = False
                time.sleep(0.6)
                assert not inner.save(key, value, expected_version)
                landed.set()
            return inner.save(key, value, expected_version)

    server, store = servers.vendor(BREVO_OK), Slow()
    with fails("store"):
        client(brevo(server.url), store=store, timeout=0.3).send(**KEYED)
    assert landed.wait(5)
    assert not client(brevo(server.url), store=store).send(**KEYED).duplicate


def test_a_claim_that_fails_leaves_the_entry_of_another_call_alone(servers: Servers) -> None:
    arrived, inner = threading.Event(), MemoryStore()

    def hang(_: Seen, __: int) -> Do:
        arrived.set()
        return "hang"

    class Once:
        is_first = True

        def load(self, key: str) -> tuple[str, int] | None:
            if self.is_first:
                self.is_first = False
                raise RuntimeError("connection lost")
            return inner.load(key)

        save = staticmethod(inner.save)

    server = servers.vendor(hang)
    with ThreadPoolExecutor(1) as threads:
        other = threads.submit(client(brevo(server.url), store=inner, timeout=1).send, **KEYED)
        assert arrived.wait(5)
        store: Store = Once()
        mailculvert = client(brevo(server.url), store=store)
        with fails("store"):
            mailculvert.send(**KEYED)
        with fails("in_progress"):
            mailculvert.send(**KEYED)
        with fails("unknown"):
            other.result()
    assert len(server.requests) == 1


def test_of_several_calls_with_one_key_at_once_only_one_sends(servers: Servers) -> None:
    def slow(_: Seen, __: int) -> Do:
        time.sleep(0.3)
        return BREVO_OK

    server, store = servers.vendor(slow), MemoryStore()

    def send(_: int) -> str:
        try:
            return client(brevo(server.url), store=store).send(**KEYED).account
        except MailculvertError as error:
            return error.code

    with ThreadPoolExecutor(5) as threads:
        assert sorted(threads.map(send, range(5))) == ["brevo", *["in_progress"] * 4]
    assert len(server.requests) == 1


def test_a_key_stays_unknown_after_an_unclear_answer(servers: Servers) -> None:
    server = servers.vendor("lose")
    mailculvert = client(brevo(server.url))
    for _ in range(2):
        with fails("unknown"):
            mailculvert.send(**KEYED)
    assert len(server.requests) == 1


def test_a_definite_failure_frees_the_key_also_for_other_content(servers: Servers) -> None:
    server = servers.vendor(in_turn(Say(400, '{"code":"missing_parameter"}'), BREVO_OK))
    mailculvert = client(brevo(server.url))
    with fails("rejected"):
        mailculvert.send(**KEYED)
    assert not mailculvert.send(**{**KEYED, "text": "better"}).duplicate


def test_a_key_whose_process_died_in_the_middle_is_unknown_and_free_after_a_day(servers: Servers) -> None:
    server, store = servers.vendor("lose"), MemoryStore()
    mailculvert = client(brevo(server.url), store=store, timeout=1)
    with fails("unknown"):
        mailculvert.send(**KEYED)

    def change(state: str, age: int) -> None:
        value, version = store.load(SHARD) or ("", 0)
        document = json.loads(value)
        for entry in document["keys"].values():
            entry |= {"state": state, "at": time.time_ns() // 1_000_000 - age}
        assert store.save(SHARD, json.dumps(document), version)

    change("sending", 1900)
    with fails("in_progress"):
        mailculvert.send(**KEYED)
    change("sending", 2100)
    for _ in range(2):
        with fails("unknown"):
            mailculvert.send(**KEYED)
    assert len(server.requests) == 1
    change("unknown", 86_400_001)
    with fails("unknown"):
        mailculvert.send(**KEYED)
    assert len(server.requests) == 2, "it was sent again"


def test_an_entry_with_an_unknown_state_is_an_error_of_the_store(servers: Servers) -> None:
    server, store = servers.vendor(BREVO_OK), MemoryStore()
    mailculvert = client(brevo(server.url), store=store)
    mailculvert.send(**KEYED)
    value, version = store.load(SHARD) or ("", 0)
    assert store.save(SHARD, value.replace('"sent"', '"queued"'), version)
    with fails("store"):
        mailculvert.send(**KEYED)
    assert len(server.requests) == 1


# What is shown -------------------------------------------------------------------------


def assert_no_credentials_in_frames(error: BaseException) -> None:
    """Tools that report errors show the variables of each frame."""
    frames = traceback.StackSummary.extract(traceback.walk_tb(error.__traceback__), capture_locals=True)
    package = os.path.dirname(_net.__file__)
    first = next(i for i, frame in enumerate(frames) if frame.filename.startswith(package))
    for frame in frames[first:]:
        shown = repr(frame.locals)
        # The last one is the password in base64, also as the end of AUTH PLAIN.
        for secret in ("Canary123", "canary-password", "Y2FuYXJ5LXBhc3N3b3Jk"):
            assert secret not in shown, frame


def test_the_text_of_a_vendor_is_in_no_variable_of_an_error(servers: Servers) -> None:
    answer = Say(400, '{"code":"missing_parameter","message":"key xkeysib-Canary123"}')
    with fails("rejected") as caught:
        client(brevo(servers.vendor(answer).url)).send(**MESSAGE)
    assert_no_credentials_in_frames(caught.value)


@needs_signals
@pytest.mark.parametrize("where", ["the answer", "the body", "AUTH PLAIN", "AUTH LOGIN", "the password"])
def test_credentials_are_in_no_variable_when_a_signal_handler_raises(where: str, servers: Servers) -> None:
    def converse(connection: socket.socket) -> None:
        connection.recv(1000)
        servers.wait(30)

    # The third line of AUTH LOGIN is the password.
    start = {"AUTH PLAIN": "AUTH PLAIN", "AUTH LOGIN": "dXNlcg==", "the password": "Y2FuYXJ5"}.get(where)
    if start:
        extensions = ("AUTH PLAIN" if where == "AUTH PLAIN" else "AUTH LOGIN",)
        account = smtp(servers.mail(when(start, "hang"), extensions=extensions).port)
    else:
        account = brevo(f"http://127.0.0.1:{servers.raw(converse)}")
    size = 14_000_000 if where == "the body" else 1
    with giving_up_after(0.6) as caught:
        client(account).send(**MESSAGE, attachments=[{"filename": "a.txt", "content": bytes(size)}])
    assert_no_credentials_in_frames(caught.value)


def test_no_text_shows_credentials_or_recipients(servers: Servers) -> None:
    def echo(seen: Seen, _: int) -> Do:
        text = f"key  xkeysib-CANARY123\n of {seen.body.decode()} {'x' * 500}"
        return Say(401, json.dumps({"code": "unauthorized", "message": text}))

    events = Recorder()
    mailculvert = client(brevo(servers.vendor(echo).url), on_event=events)
    with fails("unavailable") as caught:
        mailculvert.send(**MESSAGE)
    error = caught.value
    shown = [error, error.attempts, events, mailculvert, mailculvert._accounts, mailculvert.usage()]
    text = "".join([*map(repr, [*shown, mailculvert.verify()]), str(error), *traceback.format_exception(error)]).lower()
    assert "canary123" not in text
    assert "b@example.net" not in text
    assert_no_credentials_in_frames(error)
    [attempt] = error.attempts
    assert attempt.reason.startswith("HTTP 401 unauthorized: key *** of {")
    assert "<address>" in attempt.reason
    assert len(attempt.reason) == 300


def test_an_error_survives_pickling(servers: Servers) -> None:
    with fails("unavailable") as caught:
        client(brevo(servers.vendor(Say(401)).url)).send(**MESSAGE)
    error, copy = caught.value, pickle.loads(pickle.dumps(caught.value))
    assert (copy.code, str(copy), copy.retry_at, copy.attempts) == (
        error.code,
        str(error),
        error.retry_at,
        error.attempts,
    )


def test_an_event_handler_that_fails_changes_nothing(servers: Servers, caplog: pytest.LogCaptureFixture) -> None:
    def fail(_: object) -> None:
        raise ValueError("my own mistake")

    client(brevo(servers.vendor(BREVO_OK).url), on_event=fail).send(**MESSAGE)
    assert "my own mistake" in caplog.text


def test_verify_signs_in_sends_nothing_and_changes_nothing(servers: Servers) -> None:
    good = servers.vendor(Say(200, '{"plan":[]}'))
    bad = servers.vendor(Say(401, '{"code":"unauthorized","message":"Key not found"}'))
    store = MemoryStore()
    mailculvert = client(
        brevo(good.url, name="good"),
        brevo(bad.url, name="bad"),
        brevo(f"http://127.0.0.1:{closed_port()}", name="gone"),
        store=store,
    )
    results = asyncio.run(mailculvert.averify())
    assert [(one.account, one.ok) for one in results] == [("good", True), ("bad", False), ("gone", False)]
    assert results[1].reason == "HTTP 401 Key not found"
    assert "refused" in results[2].reason
    assert [(one.method, one.path) for one in good.requests] == [("GET", "/v3/account")]
    assert not store._documents

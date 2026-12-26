"""Runs every file of ``conformance/``, whose README says what each field means."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from support import Servers

from mailculvert import MailculvertError, _client, _quota
from mailculvert._config import Account, read_accounts
from mailculvert._errors import Invalid, clean
from mailculvert._http import Answer, Request
from mailculvert._message import Letter, read_address, read_message
from mailculvert._mime import mime
from mailculvert._net import Deadline
from mailculvert._providers import PROVIDERS, Api
from mailculvert._quota import Limit, State
from mailculvert._smtp import Server, SmtpReply, classify, parse_reply, send_smtp

FOLDER = Path(__file__).parent.parent / "conformance"
VECTORS = {path.stem: json.loads(path.read_text("ascii")) for path in FOLDER.glob("*.json")}
USED: set[str] = set()


def each(name: str, part: str | None = None) -> pytest.MarkDecorator:
    USED.add(name)
    cases = VECTORS[name][part] if part else VECTORS[name]
    assert cases
    return pytest.mark.parametrize("case", [pytest.param(one, id=f"{i}") for i, one in enumerate(cases)])


SNAKE = {
    "replyTo": "reply_to",
    "idempotencyKey": "idempotency_key",
    "contentType": "content_type",
    "contentId": "content_id",
    "apiKey": "api_key",
    "secretKey": "secret_key",
    "baseUrl": "base_url",
}


def snake(vector: dict[str, Any]) -> dict[str, Any]:
    return {SNAKE.get(name, name): value for name, value in vector.items()}


def content_of(vector: dict[str, Any]) -> str | bytes:
    if "text" in vector:
        return str(vector["text"])
    return base64.b64decode(vector["base64"]) if "base64" in vector else bytes(vector["size"])


def message_of(vector: dict[str, Any]) -> dict[str, Any]:
    message = snake(vector)
    if "attachments" in message:
        message["attachments"] = [
            {**snake(one), "content": content_of(one["content"])} for one in vector["attachments"]
        ]
    return message


def account_of(vector: dict[str, Any]) -> Account:
    return read_accounts([snake(vector)])[0]


def api_of(provider: str) -> Api:
    api = PROVIDERS[provider].api
    assert api
    return api


def moment(milliseconds: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=milliseconds)


def state_of(vector: dict[str, Any] | None) -> State:
    return _client._read_state(None if vector is None else json.dumps(vector))


def document_of(state: State) -> Any:
    return json.loads(_client._write_state(state))


def test_every_file_is_used() -> None:
    assert VECTORS.keys() == USED


@each("addresses")
def test_addresses(case: dict[str, Any]) -> None:
    if case["expect"]:
        found = read_address(case["input"])
        assert {"name": found.name, "address": found.address} == case["expect"]
    else:
        with pytest.raises(Invalid, match=case.get("errorMentions")):
            read_address(case["input"])


@each("messages")
def test_messages(case: dict[str, Any]) -> None:
    if not case["valid"]:
        with pytest.raises(MailculvertError) as caught:
            read_message(message_of(case["message"]))
        assert caught.value.code == "invalid_message"
        assert caught.value.__context__ is None
        return
    mail = read_message(message_of(case["message"]))
    if "recipients" in case:
        assert mail.recipients == case["recipients"]


@each("mime")
def test_mime(case: dict[str, Any]) -> None:
    mail = read_message(message_of(case["message"]))
    assert mail.sender
    assert mime(Letter(case["id"], moment(case["now"]), mail.sender, mail)).decode("ascii") == case["expect"]


@each("requests")
def test_requests(case: dict[str, Any]) -> None:
    account, api, expect = account_of(case["account"]), api_of(case["account"]["provider"]), case["expect"]
    mail = read_message(message_of(case["message"]))
    draft = api.draft(Letter(case["id"], moment(case["now"]), mail.sender or account.sender, mail), account)
    if isinstance(draft, str):
        assert expect == {"unsuitable": True}
        return
    request = api.request(draft, account)
    assert request.body is not None
    if "multipart" not in expect:
        assert {**shown(request), "json": json.loads(request.body)} == expect
        return
    found = shown(request)
    kind, _, boundary = found["headers"].pop("content-type").partition("; boundary=")
    assert kind == "multipart/form-data"
    assert {**found, "multipart": parts_of(request.body.decode(), boundary)} == expect


def shown(request: Request) -> dict[str, Any]:
    return {"method": request.method, "url": request.url, "headers": dict(request.headers)}


def parts_of(body: str, boundary: str) -> list[dict[str, str]]:
    first, *parts, last = f"\r\n{body}".split(f"\r\n--{boundary}")
    assert (first, last) == ("", "--\r\n")
    found = []
    for part in parts:
        head, _, value = part.removeprefix("\r\n").partition("\r\n\r\n")
        fields = dict(line.split(": ", 1) for line in head.split("\r\n"))
        disposition = re.fullmatch(
            r'form-data; name="(\w+)"(?:; filename="([\w.]+)")?', fields.pop("Content-Disposition")
        )
        assert disposition
        one = {"name": disposition[1], "value": value}
        if disposition[2]:
            one["filename"] = disposition[2]
        if "Content-Type" in fields:
            one["contentType"] = fields.pop("Content-Type")
        assert not fields
        found.append(one)
    return found


@each("answers")
def test_answers(case: dict[str, Any]) -> None:
    answer = Answer(case["status"], case["headers"], case["body"])
    reply = api_of(case["provider"]).read(answer, case["recipients"])
    assert {
        "outcome": reply.outcome,
        "messageId": reply.message_id,
        "retryAfter": reply.retry_after,
        "rejected": [one.address for one in reply.rejected],
    } == case["expect"]


@each("probes", "requests")
def test_probe_requests(case: dict[str, Any]) -> None:
    account, api = account_of(case["account"]), api_of(case["account"]["provider"])
    request = api.request(api.probe(account), account)
    body = {} if request.body is None else {"json": json.loads(request.body)}
    assert {**shown(request), **body} == case["expect"]


@each("probes", "answers")
def test_probe_answers(case: dict[str, Any]) -> None:
    ok, _ = api_of(case["provider"]).probed(Answer(case["status"], case["headers"], case["body"]))
    assert ok == case["expect"]["ok"]


@each("smtp")
def test_smtp(case: dict[str, Any]) -> None:
    reply = SmtpReply(case["code"], case["enhanced"], case["text"])
    assert classify(case["provider"], case["stage"], reply) == case["expect"]


@each("replies")
def test_replies(case: dict[str, Any]) -> None:
    reply = parse_reply(case["lines"])
    found = reply and {"code": reply.code, "enhanced": reply.enhanced, "text": reply.text}
    assert found == case["expect"]


@each("recipients")
def test_recipients(case: dict[str, Any], servers: Servers) -> None:
    said = [str(SmtpReply(**reply)) for reply in case["replies"]]
    asked = iter(said)
    server = servers.mail(lambda command: next(asked) if command.startswith("RCPT") else None)
    recipients = [f"r{i}@example.net" for i in range(len(said))]
    reply = send_smtp(
        case["provider"],
        Server("127.0.0.1", server.port, "none"),
        "a@example.com",
        recipients,
        b"A: b\r\n\r\n",
        Deadline(10),
    )
    expect = case["expect"]
    goes_on = expect["outcome"] is None
    assert sum(command.startswith("RCPT") for command in server.commands) == expect["asked"]
    expected = ("accepted", "") if goes_on else (expect["outcome"], said[expect["by"]])
    assert (reply.outcome, reply.reason) == expected
    assert [one.address for one in reply.rejected] == [recipients[i] for i in expect["refused"]]
    assert ("DATA" in server.commands, "RSET" in server.commands) == (goes_on, not goes_on)


@each("masking")
def test_masking(case: dict[str, Any]) -> None:
    assert clean(case["text"], account_of(case["account"]).secrets) == case["expect"]


@each("quota", "reserve")
def test_reserve(case: dict[str, Any]) -> None:
    limits = [Limit(**limit) for limit in case["limits"]]
    turn = _quota.reserve(limits, state_of(case["state"]), case["now"], case["recipients"])
    found: dict[str, Any]
    match turn:
        case _quota.Reserved(state):
            found = {"result": "reserved", "state": document_of(state)}
        case _quota.Full(until, _):
            found = {"result": "limit", "retryAt": until}
        case _quota.Blocked(until):
            found = {"result": "blocked", "retryAt": until}
        case _quota.TooLarge():
            found = {"result": "unsuitable"}
    assert found == case["expect"]


@each("quota", "release")
def test_release(case: dict[str, Any]) -> None:
    after = _quota.release(state_of(case["state"]), case["now"], case["reservedAt"], case["recipients"])
    assert document_of(after) == case["expect"]["state"]


@each("quota", "usage")
def test_usage(case: dict[str, Any]) -> None:
    found = [_quota.usage(Limit(**limit), state_of(case["state"]), case["now"]) for limit in case["limits"]]
    assert [{"used": one.used, "remaining": one.remaining, "resetsAt": one.resets_at} for one in found] == case[
        "expect"
    ]


@each("quota", "blocks")
def test_blocks(case: dict[str, Any]) -> None:
    assert _quota.block_for(case["outcome"], case["failures"], case["retryAfter"]) == case["expect"]


@each("quota", "failures")
def test_failures(case: dict[str, Any]) -> None:
    after = _quota.block(
        state_of(case["state"]),
        case["now"],
        case["reservedAt"],
        case["recipients"],
        case["outcome"],
        case["retryAfter"],
        case["reason"],
    )
    assert {"state": document_of(after), "isQuota": after.is_quota_block} == case["expect"]


@each("strategy")
def test_strategy(case: dict[str, Any]) -> None:
    accounts = []
    for vector in case["accounts"]:
        base = account_of({"provider": "resend", "apiKey": "k", "from": "a@example.com", "name": vector["name"]})
        limits = [Limit(**limit) for limit in vector["limits"]]
        options = {"provider": "resend", "api_key": "k", "from": "a@example.com", "weight": vector["weight"]}
        account = read_accounts([{**options, "name": base.name, "limits": vector["limits"]}])[0]
        assert list(account.limits) == limits
        accounts.append((account, state_of(vector["state"])))
    assert [one.name for one in _quota.in_order(case["strategy"], accounts, case["now"])] == case["expect"]

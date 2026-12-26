from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mailculvert import Mailculvert, MailculvertError, MemoryStore
from mailculvert._config import read_accounts
from mailculvert._quota import Limit
from mailculvert._smtp import Server

FROM = "Shop <shop@example.com>"
GMAIL = {"provider": "gmail", "username": "Me@gmail.com", "password": "abcd efgh ijkl mnop", "from": FROM}
RESEND = {"provider": "resend", "api_key": "re_canary", "from": FROM}
SMTP = {"provider": "smtp", "host": "mail.example.com", "port": 587, "from": FROM}
MAILGUN = {"provider": "mailgun", "api_key": "k", "domain": "mg.example.com", "from": FROM}


def without(account: dict[str, Any], field: str) -> dict[str, Any]:
    return {name: value for name, value in account.items() if name != field}


def test_names_limits_and_servers_that_nobody_wrote_down() -> None:
    accounts = read_accounts(
        [
            GMAIL,
            RESEND,
            SMTP,
            {**SMTP, "port": 465, "username": "U", "password": "p"},
            {**RESEND, "name": "second", "limits": []},
        ]
    )
    names = ["gmail:me@gmail.com", "resend", "smtp@mail.example.com", "smtp:u@mail.example.com", "second"]
    assert [account.name for account in accounts] == names
    assert accounts[0].server == Server("smtp.gmail.com", 465, "tls", "Me@gmail.com", "abcdefghijklmnop")
    assert accounts[0].limits == (Limit(500, "24h", "recipients"),)
    assert [account.server and account.server.security for account in accounts[2:4]] == ["starttls", "tls"]
    assert accounts[4].limits == ()
    assert read_accounts([{**RESEND, "base_url": "https://eu.example.com/"}])[0].base_url == "https://eu.example.com"


BAD_OPTIONS: list[tuple[dict[str, Any], str]] = [
    ({"accounts": None}, '"accounts"'),
    ({"accounts": []}, '"accounts"'),
    ({"accounts": RESEND}, '"accounts"'),
    ({"accounts": [RESEND], "strategy": "random"}, "strategy"),
    ({"accounts": [RESEND], "timeout": 0}, "timeout"),
    ({"accounts": [RESEND], "timeout": "60"}, "timeout"),
    ({"accounts": [RESEND], "timeout": float("nan")}, "timeout"),
    ({"accounts": [RESEND], "timeout": float("inf")}, "timeout"),
    ({"accounts": [RESEND], "store": object()}, "store"),
    ({"accounts": [RESEND], "store": MemoryStore}, "store"),
    ({"accounts": [RESEND], "on_event": 1}, "on_event"),
]
BAD_ACCOUNTS: list[tuple[list[object], str]] = [
    (["canary"], "account 1 is not a dict"),
    ([{**RESEND, "provider": "canary"}], 'account 1: "provider" is not one of gmail, resend'),
    ([{**RESEND, "provider": ["canary"]}], '"provider"'),
    ([GMAIL, without(RESEND, "api_key")], r'account 2 \(resend\): "api_key" is missing or empty'),
    ([{**RESEND, "api_key": ""}], '"api_key" is missing or empty'),
    ([{**RESEND, "api_key": None}], '"api_key" is missing or empty'),
    ([{**RESEND, "api_key": 5}], '"api_key" is empty or not text'),
    ([{**RESEND, "api_key": "re_canary\n"}], '"api_key" has a character'),
    ([{**RESEND, "password": "canary"}], '"password" is not a known field'),
    ([without(RESEND, "from")], '"from" is missing'),
    ([{**RESEND, "from": "canary"}], '"from" is not of the form'),
    ([{**RESEND, "senders": ["@canary"]}], '"senders" has no valid domain'),
    ([{**RESEND, "senders": "@example.com"}], '"senders"'),
    ([{**RESEND, "limits": [{"per": "day"}]}], '"limits".*"max"'),
    ([{**RESEND, "limits": [{"max": 0, "per": "day"}]}], '"max"'),
    ([{**RESEND, "limits": [{"max": True, "per": "day"}]}], '"max"'),
    ([{**RESEND, "limits": [{"max": 1, "per": "week"}]}], '"per"'),
    ([{**RESEND, "limits": [{"max": 1, "per": "day", "count": "bytes"}]}], '"count"'),
    ([{**RESEND, "limits": [{"max": 1, "per": "day", "cuont": "messages"}]}], '"cuont"'),
    ([{**RESEND, "weight": 1.5}], '"weight"'),
    ([{**RESEND, "base_url": "http://api.example.com"}], '"base_url" must begin with https'),
    ([{**RESEND, "base_url": "http://127.0.0.1.example.com"}], '"base_url"'),
    ([{**RESEND, "base_url": "https://canary:canary@example.com"}], '"base_url"'),
    ([{**RESEND, "base_url": "https://example.com:99999"}], '"base_url"'),
    ([{**RESEND, "base_url": "https://example.com/?canary"}], '"base_url"'),
    ([{**MAILGUN, "region": "au"}], '"region" is not one of us, eu'),
    ([{**MAILGUN, "domain": "a/../b"}], '"domain"'),
    ([{**SMTP, "username": "canary"}], '"password"'),
    ([{**SMTP, "password": "canary"}], '"username"'),
    ([{**SMTP, "port": 70_000}], '"port"'),
    ([{**SMTP, "port": "587"}], '"port"'),
    ([{**SMTP, "host": "canary\r\n"}], '"host"'),
    ([{**SMTP, "security": "none"}], '"security" can be "none" for this machine only'),
    ([{**SMTP, "security": "ssl"}], '"security"'),
    ([{**GMAIL, "username": "canary"}], '"username"'),
    ([{**GMAIL, "password": "  "}], '"password"'),
    ([RESEND, {**RESEND, "api_key": "other"}], 'called "resend": give each a name'),
    ([{**RESEND, "name": "n" * 201}], '"name"'),
]


@pytest.mark.parametrize(
    ("options", "says"), [*BAD_OPTIONS, *(({"accounts": accounts}, says) for accounts, says in BAD_ACCOUNTS)]
)
def test_a_mistake_is_refused_without_its_value(options: dict[str, Any], says: str) -> None:
    with pytest.raises(MailculvertError, match=says) as caught:
        Mailculvert(**options)
    assert caught.value.code == "invalid_config"
    assert "canary" not in str(caught.value)
    assert caught.value.__context__ is None


def test_an_async_function_is_no_handler_of_events() -> None:
    async def on_event(_: object) -> None: ...

    account: Any = RESEND
    with pytest.raises(MailculvertError, match="on_event"):
        Mailculvert([account], on_event=on_event)


def test_making_one_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    Mailculvert([{"provider": "resend", "api_key": "k", "from": FROM}])
    assert not list(tmp_path.iterdir())

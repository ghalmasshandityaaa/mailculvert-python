from __future__ import annotations

import base64
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, NoReturn, NotRequired, TypeAlias, TypedDict, TypeGuard, cast, get_args

from ._errors import Invalid
from ._message import Address, Mailbox, domain_of, read_address, same_mailbox
from ._net import is_loopback
from ._providers import PROVIDERS
from ._quota import Count, Limit, Per
from ._smtp import Security, Server


class LimitOptions(TypedDict):
    max: int
    per: Per
    """``hour``, ``day`` and ``month`` are of the UTC calendar, ``24h`` and ``31d`` roll."""
    count: NotRequired[Count]
    """``recipients`` without one."""


# `from` is a reserved word and cannot be written as a field of a class.
_From = TypedDict("_From", {"from": Address})


class _Common(_From):
    senders: NotRequired[Sequence[str]]
    """More addresses, or ``@domain``, that this account may send as."""
    name: NotRequired[str]
    """Identity in the store, in events and in results."""
    limits: NotRequired[Sequence[LimitOptions]]
    """Replaces the limits of the free plan. An empty list means no limit."""
    weight: NotRequired[int]
    """For ``round_robin``."""


class _Http(_Common):
    api_key: str
    base_url: NotRequired[str]
    """Scheme and host in place of the vendor's, for tests and regional hosts."""


class GmailAccount(_Common):
    provider: Literal["gmail"]
    username: str
    password: str
    """An app password."""


class ApiKeyAccount(_Http):
    provider: Literal["resend", "brevo", "smtp2go", "mailersend", "postmark"]


class MailjetAccount(_Http):
    provider: Literal["mailjet"]
    secret_key: str


class MailgunAccount(_Http):
    provider: Literal["mailgun"]
    domain: str
    region: NotRequired[Literal["us", "eu"]]


class SendgridAccount(_Http):
    provider: Literal["sendgrid"]
    region: NotRequired[Literal["global", "eu"]]


class SmtpAccount(_Common):
    provider: Literal["smtp"]
    host: str
    port: int
    username: NotRequired[str]
    password: NotRequired[str]
    security: NotRequired[Security]
    """``tls`` for port 465, else ``starttls``. ``none`` is for this machine only."""


AccountOptions: TypeAlias = (
    GmailAccount | ApiKeyAccount | MailjetAccount | MailgunAccount | SendgridAccount | SmtpAccount
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Account:
    """A checked account."""

    name: str
    provider: str
    sender: Mailbox
    senders: frozenset[str]
    """Mailboxes and ``@domain``s as ``same_mailbox`` writes them."""
    limits: tuple[Limit, ...]
    weight: int
    secrets: tuple[str, ...] = field(repr=False)
    """What no text may show, the longest first: a part of one that contains another would stay."""
    api_key: str = field(default="", repr=False)
    secret_key: str = field(default="", repr=False)
    domain: str = ""
    region: str = ""
    base_url: str = ""
    server: Server | None = None

    def may_send_as(self, address: str) -> bool:
        mailbox = same_mailbox(address)
        return mailbox in self.senders or f"@{domain_of(mailbox)}" in self.senders


# The keys of the store have 255 characters in SQL.
_MAX_NAME = 200
_COMMON = ("provider", "from", "senders", "name", "limits", "weight")
# Control characters and halves of characters.
_TEXT = re.compile("[^\x00-\x1f\x7f-\x9f\ud800-\udfff]+")
_VISIBLE = re.compile("[!-~]+")
_DOMAIN = re.compile("[0-9A-Za-z][0-9A-Za-z.-]*")
_HOST = re.compile("[0-9A-Za-z.:_-]+")
_BASE_URL = re.compile(r"(https?)://(\[[0-9a-f:.]+\]|[0-9a-z.-]+)(?::([0-9]{1,5}))?(?:/[!-~]*)?", re.IGNORECASE)


def read_accounts(accounts: object) -> list[Account]:
    if not isinstance(accounts, Sequence) or isinstance(accounts, str) or not accounts:
        raise Invalid('"accounts" is not a list with at least one account')
    found = [_Reader(account, index).read() for index, account in enumerate(accounts, 1)]
    names: set[str] = set()
    for account in found:
        if account.name in names:
            raise Invalid(f'two accounts are called "{account.name}": give each a name')
        names.add(account.name)
    return found


class _Reader:
    """Reads one account. Its errors name the account and the field, never the value."""

    def __init__(self, options: object, index: int) -> None:
        self._what = f"account {index}"
        if not isinstance(options, Mapping):
            raise Invalid(f"{self._what} is not a dict")
        self._options: Mapping[Any, object] = options

    def _fail(self, name: str, problem: str) -> NoReturn:
        raise Invalid(f'{self._what}: "{name}" {problem}')

    def read(self) -> Account:
        options = self._options
        kind = options.get("provider")
        if not isinstance(kind, str) or kind not in PROVIDERS:
            self._fail("provider", f"is not one of {', '.join(PROVIDERS)}")
        provider = PROVIDERS[kind]
        self._what += f" ({kind})"
        known = {*_COMMON, *provider.required, *provider.optional}
        for name in options:
            if name not in known:
                self._fail(name, "is not a known field")
        for name in ("from", *provider.required):
            if options.get(name) in (None, ""):
                self._fail(name, "is missing or empty")

        sender = self._mailbox("from", options["from"])
        common: dict[str, Any] = {
            "provider": kind,
            "sender": sender,
            "senders": self._senders(sender),
            "limits": self._limits() if "limits" in options else provider.limits,
            "weight": self._whole("weight", "is not a positive whole number") if "weight" in options else 1,
        }
        identity = kind
        if provider.api:
            api_key, secret_key = self._text("api_key", _VISIBLE), self._text("secret_key", _VISIBLE)
            region = self._text("region")
            if region and region not in provider.regions:
                self._fail("region", f"is not one of {', '.join(provider.regions)}")
            common |= {
                "api_key": api_key,
                "secret_key": secret_key,
                "domain": self._text("domain", _DOMAIN),
                "region": region,
                "base_url": self._base_url(),
            }
            secrets = {api_key, secret_key, _base64(f"{api_key}:{secret_key}"), _base64(f"api:{api_key}")}
        else:
            server = self._gmail() if kind == "gmail" else self._server()
            common["server"] = server
            if server.username is not None:
                identity += f":{server.username.lower()}"
            if kind == "smtp":
                identity += f"@{server.host.lower()}"
            secrets = {self._text("password")}
            if password := server.password:
                secrets |= {password, _base64(password), _base64(f"\0{server.username}\0{password}")}
        name = self._text("name") or identity
        if len(name) > _MAX_NAME:
            self._fail("name", f"is needed, with at most {_MAX_NAME} characters")
        return Account(name=name, secrets=tuple(sorted(secrets - {""}, key=len, reverse=True)), **common)

    def _text(self, name: str, pattern: re.Pattern[str] = _TEXT) -> str:
        """Empty when it is not given. ``pattern`` keeps what goes into a header line or a path harmless."""
        if name not in self._options:
            return ""
        value = self._options[name]
        if not isinstance(value, str) or not value:
            self._fail(name, "is empty or not text")
        if not pattern.fullmatch(value):
            self._fail(name, "has a character that is not allowed")
        return value

    def _whole(self, name: str, problem: str, most: int | None = None) -> int:
        value = self._options[name]
        if not _is_positive(value) or (most is not None and value > most):
            self._fail(name, problem)
        return value

    def _mailbox(self, name: str, value: object) -> Mailbox:
        try:
            return read_address(value)
        except Invalid as error:
            raise Invalid(f'{self._what}: "{name}" {error}') from None

    def _senders(self, sender: Mailbox) -> frozenset[str]:
        found = {same_mailbox(sender.address)}
        for one in self._list("senders"):
            if not isinstance(one, str):
                self._fail("senders", "is not a list of texts")
            # A domain is checked as part of an address.
            is_domain = one.startswith("@")
            mailbox = same_mailbox(self._mailbox("senders", f"x{one}" if is_domain else one).address)
            found.add(mailbox[1:] if is_domain else mailbox)
        return frozenset(found)

    def _list(self, name: str) -> Sequence[object]:
        value = self._options.get(name, ())
        if not isinstance(value, Sequence) or isinstance(value, str):
            self._fail(name, "is not a list")
        return value

    def _limits(self) -> tuple[Limit, ...]:
        return tuple(self._limit(one) for one in self._list("limits"))

    def _limit(self, value: object) -> Limit:
        if not isinstance(value, Mapping):
            self._fail("limits", "has an entry that is not a dict")
        for name in value:
            if name not in ("max", "per", "count"):
                self._fail("limits", f'has the unknown field "{name}"')
        most, per, count = value.get("max"), value.get("per"), value.get("count", "recipients")
        if not _is_positive(most):
            self._fail("limits", 'has a "max" that is not a positive whole number')
        if per not in get_args(Per):
            self._fail("limits", f'has a "per" that is not one of {", ".join(get_args(Per))}')
        if count not in get_args(Count):
            self._fail("limits", f'has a "count" that is not one of {", ".join(get_args(Count))}')
        return Limit(most, cast(Per, per), cast(Count, count))

    def _base_url(self) -> str:
        text = self._text("base_url")
        if not text:
            return ""
        url = _BASE_URL.fullmatch(text)
        if not url or int(url[3] or 1) not in range(1, 65_536) or "?" in text or "#" in text:
            self._fail("base_url", "is not a URL of a scheme, a host and a path")
        if url[1].lower() != "https" and not is_loopback(url[2].strip("[]").lower()):
            self._fail("base_url", "must begin with https://")
        return text.rstrip("/")

    def _gmail(self) -> Server:
        username = self._text("username")
        self._mailbox("username", username)
        # Google shows an app password in groups of four.
        password = self._text("password").replace(" ", "")
        if not password:
            self._fail("password", "is missing or empty")
        return Server("smtp.gmail.com", 465, "tls", username, password)

    def _server(self) -> Server:
        host = self._text("host", _HOST)
        port = self._whole("port", "is not a port number", 65_535)
        security = self._text("security") or ("tls" if port == 465 else "starttls")
        if security not in get_args(Security):
            self._fail("security", f"is not one of {', '.join(get_args(Security))}")
        if security == "none" and not is_loopback(host):
            self._fail("security", 'can be "none" for this machine only (localhost)')
        username, password = self._text("username"), self._text("password")
        if bool(username) != bool(password):
            self._fail("password" if username else "username", "is missing or empty")
        return Server(host, port, cast(Security, security), username or None, password or None)


def _is_positive(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _base64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()

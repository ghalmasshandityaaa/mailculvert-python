from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NotRequired, TypeAlias, TypedDict, TypeGuard

from ._errors import Invalid, MailculvertError


class NamedAddress(TypedDict):
    address: str
    name: NotRequired[str]


# `a@b.c`, `Name <a@b.c>` or the two parts.
Address: TypeAlias = str | NamedAddress


class Attachment(TypedDict):
    filename: str
    content: str | bytes | bytearray | memoryview
    """Text is sent as UTF-8."""
    content_type: NotRequired[str]
    """``application/octet-stream`` without one."""
    content_id: NotRequired[str]
    """Makes it an inline file that the HTML shows with ``cid:<content_id>``."""


# `from` is a reserved word and cannot be written as a field of a class.
_From = TypedDict("_From", {"from": NotRequired[Address]})


class Message(_From):
    """The arguments of ``send``, or the same as a dict: ``send(**message)``."""

    to: Address | Sequence[Address]
    subject: str
    text: NotRequired[str]
    """One of ``text`` and ``html`` at least."""
    html: NotRequired[str]
    from_: NotRequired[Address]
    """``from``, as a keyword argument. Only accounts that may send as this address are used."""
    cc: NotRequired[Address | Sequence[Address]]
    bcc: NotRequired[Address | Sequence[Address]]
    reply_to: NotRequired[Address]
    headers: NotRequired[Mapping[str, str]]
    attachments: NotRequired[Sequence[Attachment]]
    idempotency_key: NotRequired[str]
    """1 to 256 visible ASCII characters. The same key is sent once within 24 hours."""
    accounts: NotRequired[Sequence[str]]
    """Use only the accounts with these names."""


@dataclass(frozen=True, slots=True, repr=False)
class Mailbox:
    """This and what holds it has no ``repr``: tools that report errors show the variables of each frame."""

    name: str
    """Empty without a name."""
    address: str


@dataclass(frozen=True, slots=True, repr=False)
class File:
    filename: str
    content: bytes
    content_type: str
    content_id: str | None


@dataclass(frozen=True, slots=True, repr=False)
class Mail:
    """A checked message."""

    sender: Mailbox | None
    to: tuple[Mailbox, ...]
    cc: tuple[Mailbox, ...]
    bcc: tuple[Mailbox, ...]
    reply_to: Mailbox | None
    subject: str
    text: str | None
    html: str | None
    headers: tuple[tuple[str, str], ...]
    attachments: tuple[File, ...]
    idempotency_key: str | None
    accounts: tuple[str, ...] | None

    @property
    def recipients(self) -> list[str]:
        return [mailbox.address for mailbox in (*self.to, *self.cc, *self.bcc)]


@dataclass(frozen=True, slots=True)
class Letter:
    """A mail on its way through one account."""

    id: str
    date: datetime
    sender: Mailbox
    mail: Mail


_MISSING = object()
_MAX_RECIPIENTS = 50
_MAX_ATTACHMENTS = 25_000_000
_MAX_FILENAME = 255

# Exactly the category Cc of Unicode.
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SURROGATE = re.compile("[\ud800-\udfff]")
_NOT_IN_ADDRESS = re.compile(r'[ <>(),;:\\"\[\]]')
_LABEL = re.compile(r"[0-9A-Za-z](?:[0-9A-Za-z-]{0,61}[0-9A-Za-z])?")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_VISIBLE = re.compile(r"[!-~]{1,256}")
_HEADER_VALUE = re.compile(r"[ -~]*")
_CONTENT_ID = re.compile(r"[!#-;=?-~]{1,255}")
_CONTENT_TYPE = re.compile(
    r"[!#$&^_.+0-9A-Za-z-]+/[!#$&^_.+0-9A-Za-z-]+"
    r'(?: *; *[!#$&^_.+0-9A-Za-z-]+=(?:[!#$&^_.+:/0-9A-Za-z-]+|"[ !#-\[\]-~]*"))*'
)

_REFUSED_HEADERS = {
    "from",
    "to",
    "cc",
    "bcc",
    "reply-to",
    "sender",
    "subject",
    "date",
    "message-id",
    "return-path",
    "received",
    "mime-version",
    "dkim-signature",
    "authentication-results",
}
# The last ones would change how a vendor treats the message.
_REFUSED_PREFIXES = (
    "content-",
    "arc-",
    "x-smtpapi",
    "x-ses-",
    "x-mailgun-",
    "x-pm-",
    "x-mj-",
    "x-mailjet-",
    "x-mailin-",
    "x-sib-",
    "x-mailersend-",
    "x-smtp2go-",
    "x-msys-",
    "x-mc-",
    "resend-",
    "x-mailculvert-",
)
_MESSAGE_FIELDS = Message.__required_keys__ | Message.__optional_keys__
_ATTACHMENT_FIELDS = Attachment.__required_keys__ | Attachment.__optional_keys__

# Addresses -----------------------------------------------------------------------------


def read_address(value: object) -> Mailbox:
    if isinstance(value, str):
        return _read_text(value)
    if not isinstance(value, Mapping):
        raise Invalid("is not an address")
    name, address = value.get("name", ""), value.get("address")
    if not isinstance(name, str):
        raise Invalid("has a name that is not text")
    if not isinstance(address, str):
        raise Invalid("has no address")
    return Mailbox(_check_name(name), _check_address(address))


def _read_text(text: str) -> Mailbox:
    if not text.endswith(">"):
        return Mailbox("", _check_address(text))
    before, bracket, address = text[:-1].rpartition("<")
    if not bracket:
        raise Invalid("has a > without a <")
    address = _check_address(address)
    # `strip` without these would take more than other languages do.
    name = _check_name(before.strip(" \t"))
    if name.startswith('"'):
        quoted = _QUOTED.fullmatch(name)
        if not quoted:
            raise Invalid("has a name whose quotes do not match")
        return Mailbox(re.sub(r"\\(.)", r"\1", quoted[1]), address)
    # A comma may be the end of another address, which would get no mail.
    if re.search('[",;<>]', name):
        raise Invalid('has a name with , ; " < or >, which must be in quotes or given as {"name": ..., "address": ...}')
    return Mailbox(name, address)


def _check_name(name: str) -> str:
    if CONTROL.search(name):
        raise Invalid("has a name with a control character")
    return _well_formed(name)


def _check_address(address: str) -> str:
    if CONTROL.search(address):
        raise Invalid("contains a control character")
    local, _, domain = address.partition("@")
    if not local or not domain or "@" in domain:
        raise Invalid("is not of the form name@domain")
    if not domain.isascii():
        raise Invalid("has a domain that is not ASCII: give it in punycode (xn--)")
    if not local.isascii():
        raise Invalid("has a part before the @ that is not ASCII")
    if _NOT_IN_ADDRESS.search(address):
        raise Invalid("contains a character that is not allowed")
    if len(local) > 64 or len(address) > 254:
        raise Invalid("is too long")
    labels = domain.split(".")
    if len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels) or labels[-1].isdigit():
        raise Invalid("has no valid domain")
    return address


def domain_of(address: str) -> str:
    return address.partition("@")[2]


def same_mailbox(address: str) -> str:
    """Two spellings of one mailbox give the same text."""
    local, at, domain = address.partition("@")
    return local + at + domain.lower()


# Messages ------------------------------------------------------------------------------


def read_message(message: Mapping[str, object]) -> Mail:
    try:
        return _read(message)
    except Invalid as error:
        problem = str(error)
    # Out here, so that the error does not hold the frames that read the message.
    raise MailculvertError("invalid_message", problem)


def _read(message: Mapping[str, object]) -> Mail:
    _refuse_unknown(message, _MESSAGE_FIELDS, "the message")
    if "from" in message and "from_" in message:
        raise Invalid('"from" and "from_" are the same field')
    from_ = message.get("from", message.get("from_", _MISSING))
    seen: set[str] = set()

    def mailboxes(field: str) -> tuple[Mailbox, ...]:
        value = message.get(field, ())
        found = []
        for one in value if _is_list(value) else (value,):
            mailbox = _address(field, one)
            key = same_mailbox(mailbox.address)
            if key not in seen:
                seen.add(key)
                found.append(mailbox)
        return tuple(found)

    def optional(field: str) -> str | None:
        return _text(field, message[field]) if field in message else None

    mail = Mail(
        sender=None if from_ is _MISSING else _address("from", from_),
        to=mailboxes("to"),
        cc=mailboxes("cc"),
        bcc=mailboxes("bcc"),
        reply_to=_address("reply_to", message["reply_to"]) if "reply_to" in message else None,
        subject=_text("subject", message.get("subject")),
        text=optional("text"),
        html=optional("html"),
        headers=_headers(message.get("headers", {})),
        attachments=_attachments(message.get("attachments", ())),
        idempotency_key=optional("idempotency_key"),
        accounts=_accounts(message["accounts"]) if "accounts" in message else None,
    )
    if not mail.to:
        raise Invalid('"to" needs at least one address')
    if len(seen) > _MAX_RECIPIENTS:
        raise Invalid(f"a message has at most {_MAX_RECIPIENTS} recipients")
    if CONTROL.search(mail.subject):
        raise Invalid('"subject" contains a control character')
    if mail.text is None and mail.html is None:
        raise Invalid('"text" or "html" is missing')
    if mail.idempotency_key is not None and not _VISIBLE.fullmatch(mail.idempotency_key):
        raise Invalid('"idempotency_key" is not 1 to 256 visible ASCII characters')
    return mail


def _is_list(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray | memoryview)


def _refuse_unknown(fields: Mapping[Any, object], known: Collection[str], what: str) -> None:
    for field in fields:
        if field not in known:
            raise Invalid(f'{what} has an unknown field "{field}"')


def _well_formed(text: str) -> str:
    """File names of Python can hold halves of characters, which no encoding takes."""
    return _SURROGATE.sub("\ufffd", text)


def _text(field: str, value: object) -> str:
    if not isinstance(value, str):
        raise Invalid(f'"{field}" is missing or not text')
    return _well_formed(value)


def _address(field: str, value: object) -> Mailbox:
    try:
        return read_address(value)
    except Invalid as error:
        raise Invalid(f'an address in "{field}" {error}') from None


def _accounts(value: object) -> tuple[str, ...]:
    names = tuple(name for name in value if isinstance(name, str)) if _is_list(value) else ()
    if not _is_list(value) or not names or len(names) < len(value):
        raise Invalid('"accounts" is not a list of account names')
    return names


def _headers(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, Mapping):
        raise Invalid('"headers" is not a dict')
    seen = set()
    for name, content in value.items():
        if not isinstance(name, str) or not _TOKEN.fullmatch(name):
            raise Invalid("a header has a name that is not a token")
        lower = name.lower()
        if lower in _REFUSED_HEADERS or lower.startswith(_REFUSED_PREFIXES):
            raise Invalid(f'the header "{name}" cannot be set')
        if lower in seen:
            raise Invalid(f'the header "{name}" is there twice')
        seen.add(lower)
        if not isinstance(content, str) or not _HEADER_VALUE.fullmatch(content):
            raise Invalid(f'the header "{name}" is not text of visible ASCII characters and spaces')
    return tuple(value.items())


def _attachments(value: object) -> tuple[File, ...]:
    if not _is_list(value):
        raise Invalid('"attachments" is not a list')
    files = tuple(_attachment(one) for one in value)
    if sum(len(file.content) for file in files) > _MAX_ATTACHMENTS:
        raise Invalid(f"the attachments have more than {_MAX_ATTACHMENTS} bytes")
    return files


def _attachment(value: object) -> File:
    if not isinstance(value, Mapping):
        raise Invalid("an attachment is not a dict")
    _refuse_unknown(value, _ATTACHMENT_FIELDS, "an attachment")
    filename = _text("filename", value.get("filename"))
    if not filename or CONTROL.search(filename) or len(filename.encode()) > _MAX_FILENAME:
        raise Invalid(f'"filename" is empty, longer than {_MAX_FILENAME} bytes or has a control character')
    content_type = value.get("content_type", "application/octet-stream")
    if (
        not isinstance(content_type, str)
        or len(content_type) > 255
        or not _CONTENT_TYPE.fullmatch(content_type)
        # Neither may be sent as base64 (RFC 2046 section 5).
        or content_type.lower().startswith(("multipart/", "message/"))
    ):
        raise Invalid('"content_type" is not a media type that an attachment can have')
    content_id = value.get("content_id")
    if "content_id" in value and not (isinstance(content_id, str) and _CONTENT_ID.fullmatch(content_id)):
        raise Invalid('"content_id" is not visible ASCII without quotes and angle brackets')
    content = value.get("content")
    if isinstance(content, str):
        content = _well_formed(content).encode()
    elif not isinstance(content, bytes | bytearray | memoryview):
        raise Invalid('"content" of an attachment is neither text nor bytes')
    return File(filename, bytes(content), content_type, content_id)


def fingerprint(mail: Mail) -> str:
    """Of everything but the key. The length in front of each part keeps two messages from giving one text."""
    digest = hashlib.sha256()

    def add(part: str | bytes) -> None:
        data = part.encode() if isinstance(part, str) else part
        digest.update(b"%d:" % len(data))
        digest.update(data)

    def add_list(parts: Iterable[str | bytes | None]) -> None:
        given = [part for part in parts if part is not None]
        add(str(len(given)))
        for part in given:
            add(part)

    for mailboxes in ([mail.sender], mail.to, mail.cc, mail.bcc, [mail.reply_to]):
        add_list(part for one in mailboxes if one for part in (one.name, one.address))
    add(mail.subject)
    add_list([mail.text])
    add_list([mail.html])
    add_list(part for header in mail.headers for part in header)
    add_list(
        part
        for file in mail.attachments
        for part in (file.filename, file.content_type, file.content_id or "", file.content)
    )
    add_list(mail.accounts or ())
    return digest.hexdigest()

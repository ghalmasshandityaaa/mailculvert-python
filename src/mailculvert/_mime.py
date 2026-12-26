from __future__ import annotations

import base64
import re
from email.utils import format_datetime
from urllib.parse import quote

from ._message import File, Letter, Mailbox, domain_of

_CRLF = "\r\n"
# RFC 2047 section 2: no line with an encoded word is longer.
_LINE = 76
# Bytes per encoded word, so that the first one also fits behind `Reply-To: `.
_WORD = 39

# Also what a reader would not give back as it was.
_MUST_ENCODE = re.compile(r"[^\x20-\x7e]|=\?|\A | \Z")


def mime(letter: Letter) -> bytes:
    """The whole message in ASCII. ``Bcc`` is never in it."""
    mail = letter.mail
    addresses = (
        ("From", (letter.sender,)),
        ("Reply-To", (mail.reply_to,) if mail.reply_to else ()),
        ("To", mail.to),
        ("Cc", mail.cc),
    )
    head = [
        f"Date: {format_datetime(letter.date)}",
        f"Message-ID: {message_id(letter)}",
        *(f"{name}: {f',{_CRLF} '.join(map(header_mailbox, some))}" for name, some in addresses if some),
        f"Subject: {_encoded_words(mail.subject)}"
        if _MUST_ENCODE.search(mail.subject)
        else _fold("Subject", mail.subject),
        *(_fold(name, value) for name, value in mail.headers),
        "MIME-Version: 1.0",
    ]
    return (_CRLF.join(head) + _CRLF).encode("ascii") + _content(letter) + b"\r\n"


# Header --------------------------------------------------------------------------------


def message_id(letter: Letter) -> str:
    return f"<{letter.id}@{domain_of(letter.sender.address)}>"


def header_mailbox(mailbox: Mailbox) -> str:
    """A mailbox as a header field has it."""
    if not mailbox.name:
        return mailbox.address
    if _MUST_ENCODE.search(mailbox.name) or len(mailbox.name) > 60:
        return f"{_encoded_words(mailbox.name)}{_CRLF} <{mailbox.address}>"
    return f"{quoted(mailbox.name)} <{mailbox.address}>"


def quoted(text: str) -> str:
    return '"' + re.sub(r'(["\\])', r"\\\1", text) + '"'


def _encoded_words(text: str) -> str:
    words, word = [], b""
    for character in text:
        encoded = character.encode()
        if len(word) + len(encoded) > _WORD:
            words.append(word)
            word = b""
        word += encoded
    words.append(word)
    return f"{_CRLF} ".join(f"=?UTF-8?B?{base64.b64encode(word).decode()}?=" for word in words)


def _fold(name: str, value: str) -> str:
    """Breaks lines in front of a space, which stays."""
    lines = []
    line = f"{name}:"
    is_breakable = False
    for word in value.split(" "):
        if is_breakable and word and len(line) + 1 + len(word) > _LINE:
            lines.append(line)
            line = ""
            is_breakable = False
        line += f" {word}"
        is_breakable = is_breakable or word != ""
    return _CRLF.join([*lines, line])


# Content -------------------------------------------------------------------------------


def _content(letter: Letter) -> bytes:
    """The header fields of a part, an empty line and its body, without a line end."""
    mail = letter.mail
    texts = [
        (f"text/{kind}", _text_part(kind, text))
        for kind, text in (("plain", mail.text), ("html", mail.html))
        if text is not None
    ]
    root_type, root = texts[0]
    if len(texts) > 1:
        root_type = "multipart/alternative"
        root = _multipart("alternative", letter.id, [part for _, part in texts])
    inline = [_file_part(file) for file in mail.attachments if file.content_id is not None]
    others = [_file_part(file) for file in mail.attachments if file.content_id is None]
    if inline:
        root = _multipart("related", letter.id, [root, *inline], f'type="{root_type}"')
    if others:
        root = _multipart("mixed", letter.id, [root, *others])
    return root


def _multipart(kind: str, identity: str, parts: list[bytes], *parameters: str) -> bytes:
    # No part can contain the boundary: every body is base64, which has no hyphen.
    boundary = f"{kind}-{identity}"
    fields = f";{_CRLF} ".join([f"Content-Type: multipart/{kind}", *parameters, f'boundary="{boundary}"'])
    mark = f"--{boundary}".encode()
    lines = [fields.encode(), b""]
    for part in parts:
        lines += [mark, part]
    return b"\r\n".join([*lines, mark + b"--"])


def _text_part(kind: str, text: str) -> bytes:
    # RFC 2045 section 6.8: lines of text end with CRLF before they are encoded.
    canonical = re.sub(r"\r\n|\r|\n", _CRLF, text)
    return _part([f"Content-Type: text/{kind}; charset=utf-8"], canonical.encode())


def _file_part(file: File) -> bytes:
    if file.filename.isascii():
        name = f"filename={quoted(file.filename)}"
    else:
        # RFC 2231 section 7. `quote` lets `~` stay, which the vectors do not.
        name = "filename*=UTF-8''" + quote(file.filename, safe="").replace("~", "%7E")
    kind = "attachment" if file.content_id is None else "inline"
    head = [f"Content-Type: {file.content_type}", f"Content-Disposition: {kind};{_CRLF} {name}"]
    if file.content_id is not None:
        head.append(f"Content-ID: <{file.content_id}>")
    return _part(head, file.content)


def _part(head: list[str], body: bytes) -> bytes:
    lines = base64.encodebytes(body).splitlines()
    fields = [*head, "Content-Transfer-Encoding: base64", ""]
    return b"\r\n".join([_CRLF.join(fields).encode(), *lines])

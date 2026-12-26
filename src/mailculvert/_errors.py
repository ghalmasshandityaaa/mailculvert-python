from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypeAlias

ErrorCode: TypeAlias = Literal[
    "invalid_config",
    "invalid_message",
    "rejected",
    "quota_exhausted",
    "unavailable",
    "unknown",
    "in_progress",
    "idempotency_conflict",
    "store",
]

Outcome: TypeAlias = Literal[
    "accepted",
    "quota",
    "throttled",
    "auth",
    "transient",
    "deferred",
    "unsuitable",
    "rejected",
    "unclear",
]


@dataclass(frozen=True, slots=True)
class Attempt:
    """What became of the message at one account."""

    account: str
    provider: str
    outcome: Outcome
    reason: str
    at: datetime


class MailculvertError(Exception):
    """The only error of this package. ``code`` says what happened, and whether anything was sent."""

    code: ErrorCode
    message: str
    retry_at: datetime | None
    """The earliest moment at which the same message could be sent."""
    attempts: tuple[Attempt, ...]

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retry_at: datetime | None = None,
        attempts: Iterable[Attempt] = (),
    ) -> None:
        # Both, so that the error survives pickling on its way through a job queue.
        super().__init__(code, message)
        self.code = code
        self.message = message
        self.retry_at = retry_at
        self.attempts = tuple(attempts)

    def __str__(self) -> str:
        return self.message


class Invalid(Exception):
    """A sentence that says what is wrong with an input, without the value."""


# The white space of the conformance vectors. `\s` of Python means others.
SPACE = "\t\n\v\f\r \xa0\u1680" + "".join(map(chr, range(0x2000, 0x200B))) + "\u2028\u2029\u202f\u205f\u3000\ufeff"
_WORD_ENDS = re.compile(rf"""([{SPACE}<>()\[\]{{}}"',;:|]+)""")
_ADDRESS = re.compile("@|%40")
_GAPS = re.compile(rf"[{SPACE}\x00-\x1f\x7f-\x9f]+")


def clean(text: str, secrets: Sequence[str]) -> str:
    """The text of a vendor or a server without credentials and addresses, on one line and short.

    ``secrets`` has the longest first.
    """
    for secret in secrets:
        text = re.sub(re.escape(secret), "***", text, flags=re.IGNORECASE | re.ASCII)
    words = ("<address>" if _ADDRESS.search(word) else word for word in _WORD_ENDS.split(text))
    masked = "".join(words).replace("<<address>>", "<address>")
    return _GAPS.sub(" ", masked).strip(" ")[:300]

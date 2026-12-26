from __future__ import annotations

from dataclasses import dataclass, field

from ._errors import Outcome


@dataclass(frozen=True, slots=True)
class Rejection:
    """A recipient that does not get a message which others get."""

    address: str
    reason: str


@dataclass(frozen=True, slots=True)
class Reply:
    """What a vendor or a server made of a message."""

    outcome: Outcome
    reason: str = field(default="", repr=False)
    """For people. May hold secrets and addresses until the client has cleaned it."""
    message_id: str | None = None
    rejected: tuple[Rejection, ...] = field(default=(), repr=False)
    retry_after: int | None = None
    """Seconds."""

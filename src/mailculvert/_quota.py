"""The state of one account and all arithmetic on it. Pure functions: ``now`` is given, in milliseconds since 1970."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol, TypeAlias, TypeVar

SLOT = 900_000
DAY = 86_400_000
_SLOTS_PER_HOUR = 4
_SLOTS_PER_DAY = 96
# How many slots and days are kept: the length of the rolling windows, which hold one more than 24 hours and 31 days.
_KEPT_SLOTS = 97
_KEPT_DAYS = 32

Per: TypeAlias = Literal["hour", "day", "month", "24h", "31d"]
Count: TypeAlias = Literal["recipients", "messages"]
Strategy: TypeAlias = Literal["priority", "round_robin", "least_used"]
Blocking: TypeAlias = Literal["quota", "throttled", "auth", "transient"]


@dataclass(frozen=True, slots=True)
class Limit:
    max: int
    per: Per
    """``hour``, ``day`` and ``month`` are of the UTC calendar, ``24h`` and ``31d`` roll."""
    count: Count = "recipients"

    def __str__(self) -> str:
        return f"{self.max} {self.count} per {self.per}"


# Number of the slot or day, messages, recipients.
Entry: TypeAlias = tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class State:
    slots: tuple[Entry, ...] = ()
    days: tuple[Entry, ...] = ()
    blocked_until: int = 0
    blocked_reason: str = ""
    failures: int = 0

    @property
    def is_quota_block(self) -> bool:
        return self.blocked_reason.startswith("quota")


def _month_ends(day: int) -> int:
    date = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(days=day)
    following = datetime(date.year + date.month // 12, date.month % 12 + 1, 1, tzinfo=UTC)
    return int(following.timestamp()) * 1000


# When an entry stops counting in a window. An entry of the future counts already.
_LEAVES: dict[Per, Callable[[int], int]] = {
    "hour": lambda slot: (slot // _SLOTS_PER_HOUR + 1) * _SLOTS_PER_HOUR * SLOT,
    "day": lambda slot: (slot // _SLOTS_PER_DAY + 1) * _SLOTS_PER_DAY * SLOT,
    "24h": lambda slot: (slot + _KEPT_SLOTS) * SLOT,
    "month": _month_ends,
    "31d": lambda day: (day + _KEPT_DAYS) * DAY,
}


def _counted(limit: Limit, state: State, now: int) -> list[tuple[int, int]]:
    """Amounts that count now and when each leaves, oldest first."""
    leaves = _LEAVES[limit.per]
    entries = state.days if limit.per in ("month", "31d") else state.slots
    amounts = ((messages if limit.count == "messages" else to, leaves(index)) for index, messages, to in entries)
    return [(amount, end) for amount, end in amounts if amount > 0 and end > now]


@dataclass(frozen=True, slots=True)
class Usage:
    used: int
    remaining: int
    resets_at: int | None
    """When capacity next comes back; ``None`` when nothing is used."""


def usage(limit: Limit, state: State, now: int) -> Usage:
    entries = _counted(limit, state, now)
    used = sum(amount for amount, _ in entries)
    return Usage(used, max(0, limit.max - used), entries[0][1] if entries else None)


def _fits_at(limit: Limit, state: State, now: int, cost: int) -> int:
    """The first moment at which ``cost`` fits, which is at most ``limit.max``."""
    entries = _counted(limit, state, now)
    used = sum(amount for amount, _ in entries)
    at = now
    for amount, end in entries:
        if used + cost <= limit.max:
            break
        used -= amount
        at = end
    return at


@dataclass(frozen=True, slots=True)
class Reserved:
    state: State


@dataclass(frozen=True, slots=True)
class Blocked:
    retry_at: int


@dataclass(frozen=True, slots=True)
class Full:
    retry_at: int
    limit: Limit


@dataclass(frozen=True, slots=True)
class TooLarge:
    """More than the limit itself. It never fits."""

    limit: Limit


def reserve(limits: Sequence[Limit], state: State, now: int, recipients: int) -> Reserved | Blocked | Full | TooLarge:
    """One message to ``recipients`` addresses, in every limit or in none."""
    costs = [(limit, 1 if limit.count == "messages" else recipients) for limit in limits]
    for limit, cost in costs:
        if cost > limit.max:
            return TooLarge(limit)
    if state.blocked_until > now:
        return Blocked(state.blocked_until)
    fits = [Full(_fits_at(limit, state, now, cost), limit) for limit, cost in costs]
    last = max(fits, key=lambda one: one.retry_at, default=None)
    if last and last.retry_at > now:
        return last
    return Reserved(_change(state, now, now, 1, recipients))


def release(state: State, now: int, reserved_at: int, recipients: int) -> State:
    """Takes a reservation of the moment ``reserved_at`` back."""
    return _change(state, now, reserved_at, -1, -recipients)


def _change(state: State, now: int, at: int, messages: int, recipients: int) -> State:
    def apply(entries: Iterable[Entry], unit: int, kept: int) -> tuple[Entry, ...]:
        found = {index: (index, sent, to) for index, sent, to in entries}
        index = at // unit
        _, sent, to = found.get(index, (index, 0, 0))
        found[index] = (index, max(0, sent + messages), max(0, to + recipients))
        oldest = now // unit - kept + 1
        return tuple(sorted(one for one in found.values() if one[0] >= oldest and (one[1] > 0 or one[2] > 0)))

    return replace(state, slots=apply(state.slots, SLOT, _KEPT_SLOTS), days=apply(state.days, DAY, _KEPT_DAYS))


def block_for(outcome: Blocking, failures: int, retry_after: int | None) -> int:
    """How many milliseconds an account rests after its ``failures``-th failure in a row. ``retry_after`` in seconds."""

    def growing(first: int, most: int) -> int:
        # The power is bounded as well, or a long row of failures would compute with huge numbers.
        return min(most, first * 2 ** min(failures - 1, 16))

    if outcome == "auth":
        return 600_000
    if outcome == "transient":
        return growing(5000, 300_000)
    if retry_after is not None:
        return retry_after * 1000
    return 3_600_000 if outcome == "quota" else growing(1000, 60_000)


def block(
    state: State, now: int, reserved_at: int, recipients: int, outcome: Blocking, retry_after: int | None, reason: str
) -> State:
    """Takes the reservation back and lets the account rest. A longer block that is there already stays."""
    after = replace(release(state, now, reserved_at, recipients), failures=state.failures + 1)
    until = now + block_for(outcome, after.failures, retry_after)
    if until <= state.blocked_until:
        return after
    return replace(after, blocked_until=until, blocked_reason=f"{outcome}: {reason}" if reason else outcome)


class _Ranked(Protocol):
    @property
    def limits(self) -> Sequence[Limit]: ...
    @property
    def weight(self) -> int: ...


R = TypeVar("R", bound=_Ranked)


def in_order(strategy: Strategy, accounts: Iterable[tuple[R, State]], now: int) -> list[R]:
    """The accounts in the order in which they are tried. Equal ones keep the order of the list."""

    def rank(one: tuple[R, State]) -> float:
        account, state = one
        if strategy == "priority":
            return 0
        if strategy == "round_robin":
            return usage(Limit(1, "24h", "messages"), state, now).used / account.weight
        return max((usage(limit, state, now).used / limit.max for limit in account.limits), default=0)

    return [account for account, _ in sorted(accounts, key=rank)]

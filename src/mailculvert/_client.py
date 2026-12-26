from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import random
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, TypeAlias, TypeVar, Unpack, get_args

from ._config import Account, AccountOptions, read_accounts
from ._errors import Attempt, Invalid, MailculvertError, Outcome, clean
from ._http import NoAnswer, exchange
from ._message import Letter, Mail, Message, fingerprint, read_message
from ._mime import mime
from ._net import Deadline, bounded
from ._providers import PROVIDERS
from ._quota import (
    Blocked,
    Count,
    Full,
    Per,
    Reserved,
    State,
    Strategy,
    TooLarge,
    block,
    in_order,
    release,
    reserve,
    usage,
)
from ._reply import Rejection, Reply
from ._smtp import send_smtp, verify_smtp
from ._stores import FileStore, Store

_log = logging.getLogger("mailculvert")


@dataclass(frozen=True, slots=True)
class Result:
    """A message that was sent."""

    id: str
    account: str
    provider: str
    message_id: str | None
    """The vendor's own ID of the message, if it told one."""
    accepted: tuple[str, ...]
    rejected: tuple[Rejection, ...]
    """Recipients that the provider refused while it took the others."""
    attempts: tuple[Attempt, ...]
    duplicate: bool
    """The message was sent earlier with the same idempotency key, and this is the result of then."""


@dataclass(frozen=True, slots=True)
class LimitUsage:
    max: int
    per: Per
    count: Count
    used: int
    remaining: int
    resets_at: datetime | None
    """When capacity next comes back; ``None`` when nothing is used."""


@dataclass(frozen=True, slots=True)
class AccountUsage:
    account: str
    provider: str
    limits: tuple[LimitUsage, ...]
    blocked_until: datetime | None
    blocked_reason: str


@dataclass(frozen=True, slots=True)
class Verification:
    account: str
    ok: bool
    reason: str


EventType: TypeAlias = Literal["sent", "attempt_failed", "account_blocked", "failed", "store_error"]


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """Never holds recipients, content or credentials."""

    type: EventType
    id: str
    """Of the message, as in its result."""
    account: str | None = None
    provider: str | None = None
    outcome: Outcome | None = None
    reason: str = ""
    at: datetime


# For the state after an answer, which is written even when the time of the call is over.
_AFTERMATH = 10.0
# What a hand-over needs of the time of the call, or half of that if it is less. With less, an answer would be lost.
_HAND_OVER = 5.0
# How long an account that refused a recipient for now is left out of this call. Other messages can go through it.
_DEFERRED = 300_000
# Pauses before the same request goes to Resend again, which knows it by its key.
_RESEND_PAUSES = (1.0, 3.0)
_KEY_LIFETIME = 86_400_000
_MAX_TIMEOUT = 2_000_000

# Hands over a message, and calls the function that it is given just before the vendor can have got it.
_HandOver: TypeAlias = Callable[[Deadline, Callable[[], None]], Reply]
_KeyEntry: TypeAlias = dict[str, Any]
D = TypeVar("D")
R = TypeVar("R")


@dataclass(slots=True)
class _Job:
    """One message on its way."""

    id: str
    mail: Mail
    recipients: list[str] = field(repr=False)
    date: datetime
    deadline: Deadline
    # Without the time that a hand-over needs.
    latest: Deadline
    attempts: list[Attempt] = field(default_factory=list)
    # Somebody has it, or may have it.
    is_handed_over: bool = False

    def hand_over(self) -> None:
        self.is_handed_over = True


@dataclass(frozen=True, slots=True)
class _Waiting:
    """An account that could send the message, but not before ``until``."""

    account: str
    until: int
    reason: str
    is_quota: bool = False


@dataclass(slots=True)
class _Candidate:
    """An account on the way of one message, with its request once it has been written."""

    account: Account
    hand_over: _HandOver | None = None
    # It refused a recipient for now.
    deferred: _Waiting | None = None


@dataclass(frozen=True, slots=True)
class _Taken:
    """A reservation."""

    at: int
    state: State


class _NoTurn(MailculvertError):
    """The time was over before the store was asked, because other threads of this process were at the document."""


class Mailculvert:
    """Sends email through the first of its accounts that can.

    One object can be shared by all threads, and by the processes of a server that forks, but a pool of database
    connections in its store cannot: see ``PostgresStore``. There is nothing to close.

    ``accounts`` are dicts in order of preference; ``timeout`` is in seconds, for a whole ``send``; ``store`` is
    ``FileStore()`` without one. ``on_event`` is called with an ``Event`` in the thread that sends, and ``send`` waits
    for it. Raises ``MailculvertError`` with the code ``invalid_config``.
    """

    def __init__(
        self,
        accounts: Sequence[AccountOptions],
        *,
        strategy: Strategy = "priority",
        store: Store | None = None,
        timeout: float = 60,
        on_event: Callable[[Event], object] | None = None,
    ) -> None:
        problem = _problem_of(strategy, store, timeout, on_event)
        try:
            self._accounts = read_accounts(accounts)
        except Invalid as error:
            problem = problem or str(error)
        if problem:
            raise MailculvertError("invalid_config", problem)
        self._strategy: Strategy = strategy
        self._store: Store = FileStore() if store is None else store
        self._timeout = timeout
        self._on_event = on_event
        self._secrets = sorted((one for account in self._accounts for one in account.secrets), key=len, reverse=True)
        self._renew_locks()

    def _renew_locks(self) -> None:
        # One for each document, so that this process does not compete with itself.
        keys = [*(_key_of(account) for account in self._accounts), *(f"keys/{digit}" for digit in "0123456789abcdef")]
        self._locks = {key: threading.RLock() for key in keys}
        self._pid = os.getpid()

    def __repr__(self) -> str:
        return f"<Mailculvert {', '.join(account.name for account in self._accounts)}>"

    def send(self, **message: Unpack[Message]) -> Result:
        """Sends one message. ``from`` is written ``from_`` here, or comes from a dict: ``send(**message)``.

        Raises ``MailculvertError``.
        """
        mail = read_message(message)
        accounts = self._accounts_for(mail)
        job = _Job(
            id=str(uuid.uuid4()),
            mail=mail,
            recipients=mail.recipients,
            date=datetime.now(UTC),
            deadline=Deadline(self._timeout),
            latest=Deadline(self._timeout - min(_HAND_OVER, self._timeout / 2)),
        )
        try:
            return self._send_once(job, accounts)
        except MailculvertError as error:
            error.attempts = tuple(job.attempts)
            self._emit("failed", job.id, reason=f"{error.code}: {error}")
            raise

    def usage(self) -> list[AccountUsage]:
        """What each account has used and has left. Changes nothing."""
        deadline = Deadline(self._timeout)
        return [self._usage_of(account, deadline) for account in self._accounts]

    def verify(self) -> list[Verification]:
        """Signs in to each account and sends nothing."""
        deadline = Deadline(self._timeout)

        def verify(account: Account) -> Verification:
            ok, reason = _verify(account, deadline)
            return Verification(account.name, ok, clean(reason, account.secrets))

        with ThreadPoolExecutor(len(self._accounts), "mailculvert") as threads:
            return list(threads.map(verify, self._accounts))

    async def asend(self, **message: Unpack[Message]) -> Result:
        """``send`` in a thread of the event loop's default executor, which has few threads on a small machine.

        Cancelling the task does not stop a message that is on its way: it may still go out. It is counted, and its
        idempotency key keeps the result; only the caller does not hear of it. ``on_event`` does.
        """
        return await asyncio.to_thread(self.send, **message)

    async def ausage(self) -> list[AccountUsage]:
        """``usage`` in a thread."""
        return await asyncio.to_thread(self.usage)

    async def averify(self) -> list[Verification]:
        """``verify`` in a thread."""
        return await asyncio.to_thread(self.verify)

    def _accounts_for(self, mail: Mail) -> list[Account]:
        known = {account.name for account in self._accounts}
        if mail.accounts is not None and not known.issuperset(mail.accounts):
            raise MailculvertError("invalid_message", '"accounts" names an account that does not exist')
        usable = [
            account
            for account in self._accounts
            if (mail.accounts is None or account.name in mail.accounts)
            and (mail.sender is None or account.may_send_as(mail.sender.address))
        ]
        if not usable:
            raise MailculvertError("invalid_message", 'no account may send as the "from" of the message')
        return usable

    def _usage_of(self, account: Account, deadline: Deadline) -> AccountUsage:
        state = self._state_of(account, deadline)
        now = _now()
        limits = []
        for limit in account.limits:
            found = usage(limit, state, now)
            resets_at = None if found.resets_at is None else _moment(found.resets_at)
            limits.append(LimitUsage(limit.max, limit.per, limit.count, found.used, found.remaining, resets_at))
        is_blocked = state.blocked_until > now
        return AccountUsage(
            account=account.name,
            provider=account.provider,
            limits=tuple(limits),
            blocked_until=_moment(state.blocked_until) if is_blocked else None,
            blocked_reason=state.blocked_reason if is_blocked else "",
        )

    # Idempotency -------------------------------------------------------------------------

    def _send_once(self, job: _Job, accounts: list[Account]) -> Result:
        key = job.mail.idempotency_key
        if key is None:
            return self._deliver(job, accounts)
        digest = hashlib.sha256(key.encode()).hexdigest()
        claim: _KeyEntry = {"state": "sending", "fingerprint": fingerprint(job.mail), "id": job.id}
        try:
            earlier = self._claim(job, digest, claim)
        except BaseException as error:
            # The entry may have been saved all the same, and would stand in the way for a day.
            if not isinstance(error, MailculvertError) or error.code == "store":
                self._finish(job, digest, None)
            raise
        if earlier:
            return earlier
        entry: _KeyEntry | None = None
        try:
            result = self._deliver(job, accounts)
            entry = {**claim, "state": "sent", "result": _to_json(result)}
            return result
        finally:
            # Whatever ended it, also an exception of a signal handler: without a result only one that nobody can
            # have frees the key.
            if entry is None and job.is_handed_over:
                entry = {**claim, "state": "unknown"}
            self._finish(job, digest, entry)

    def _claim(self, job: _Job, digest: str, claim: _KeyEntry) -> Result | None:
        """Marks the key as being sent, or gives the result of an earlier call."""

        def change(entry: _KeyEntry | None, now: int) -> tuple[_KeyEntry | None, _KeyEntry | None]:
            if entry is None:
                return None, {**claim, "at": now}
            # An earlier save of this call counted, although the store said otherwise.
            if entry["state"] == "sending" and entry["id"] == job.id:
                return None, entry
            is_ours = entry["fingerprint"] == claim["fingerprint"]
            if entry["state"] == "sending" and is_ours and now - entry["at"] >= self._timeout * 2000:
                # Its process died.
                entry = {**entry, "state": "unknown"}
            return entry, entry

        found = self._update_key(digest, job.deadline, change, latest=job.latest)
        if found is None:
            return None
        if found["fingerprint"] != claim["fingerprint"]:
            raise MailculvertError("idempotency_conflict", "another message has been sent with this idempotency key")
        if found["state"] == "sent":
            return replace(_from_json(found["result"]), duplicate=True)
        if found["state"] == "sending":
            raise MailculvertError("in_progress", "a message with this idempotency key is being sent now")
        raise MailculvertError(
            "unknown",
            "a message with this idempotency key was handed over earlier and the answer was lost: "
            "it may have been sent",
        )

    def _finish(self, job: _Job, digest: str, entry: _KeyEntry | None) -> None:
        """Replaces the claim of this call, or takes it away."""

        def change(found: _KeyEntry | None, now: int) -> tuple[None, _KeyEntry | None]:
            is_other = found is not None and found["id"] != job.id
            if is_other:
                return None, found
            return None, {**entry, "at": now} if entry else None

        # Always a new version: the save of a claim that nobody waits for any more must not find the old one.
        self._aftermath(job.id, lambda deadline: self._update_key(digest, deadline, change, always=True))

    def _update_key(
        self,
        digest: str,
        deadline: Deadline,
        change: Callable[[_KeyEntry | None, int], tuple[R, _KeyEntry | None]],
        *,
        always: bool = False,
        latest: Deadline | None = None,
    ) -> R:
        """``change`` gives a result and what the entry is from now on. ``always`` saves it even if it is the same."""

        def on_document(keys: dict[str, _KeyEntry], now: int) -> tuple[R, dict[str, _KeyEntry] | None]:
            alive = {name: entry for name, entry in keys.items() if now - entry["at"] < _KEY_LIFETIME}
            found = alive.pop(digest, None)
            result, entry = change(found, now)
            if entry is found and not always:
                return result, None
            return result, alive if entry is None else {**alive, digest: entry}

        return self._update(f"keys/{digest[0]}", deadline, _read_keys, on_document, _write_keys, latest)

    # Delivery ----------------------------------------------------------------------------

    def _deliver(self, job: _Job, accounts: list[Account]) -> Result:
        candidates = [_Candidate(account) for account in accounts]
        while True:
            waiting: list[_Waiting] = []
            for candidate in self._in_order(candidates, job):
                turn = self._try(job, candidate)
                if isinstance(turn, Result):
                    return turn
                if turn is None:
                    candidates.remove(candidate)
                else:
                    waiting.append(turn)
            reasons = "; ".join(
                [f"{one.account}: {one.reason}" for one in job.attempts if one.outcome == "unsuitable"]
                + [f"{one.account}: {one.reason}" for one in waiting]
            )
            if not waiting:
                raise MailculvertError("rejected", f"no account can send this message ({reasons})")
            until = min(one.until for one in waiting)
            pause = max(0, until - _now()) / 1000
            if job.latest.is_over(pause):
                is_quota = all(one.is_quota for one in waiting)
                text = "every usable account is at its limit" if is_quota else "no account could send the message"
                raise MailculvertError(
                    "quota_exhausted" if is_quota else "unavailable",
                    f"{text} ({reasons})",
                    retry_at=_moment(until),
                )
            time.sleep(pause)

    def _in_order(self, candidates: list[_Candidate], job: _Job) -> list[_Candidate]:
        if self._strategy == "priority" or len(candidates) == 1:
            return list(candidates)
        by_name = {candidate.account.name: candidate for candidate in candidates}
        try:
            states = [(one.account, self._state_of(one.account, job.deadline, job.latest)) for one in candidates]
        except _NoTurn:
            return list(candidates)
        return [by_name[account.name] for account in in_order(self._strategy, states, _now())]

    def _try(self, job: _Job, candidate: _Candidate) -> Result | _Waiting | None:
        """Reserves, hands over and acts on the outcome. ``None`` when this account cannot send the message.

        Raises when the message must not go to another account.
        """
        account = candidate.account
        if candidate.deferred and candidate.deferred.until > _now():
            return candidate.deferred
        if job.deadline.is_over():
            return _no_time(account)
        if not candidate.hand_over:
            letter = Letter(job.id, job.date, job.mail.sender or account.sender, job.mail)
            hand_over = _write(account, letter, job.recipients)
            if isinstance(hand_over, str):
                self._note(job, account, Reply("unsuitable", hand_over))
                return None
            candidate.hand_over = hand_over

        try:
            turn = self._reserve(account, job)
        except _NoTurn:
            turn = None
        if turn is None:
            return _no_time(account)
        if isinstance(turn, TooLarge):
            self._note(job, account, Reply("unsuitable", f"the message is larger than the limit of {turn.limit}"))
            return None
        if isinstance(turn, _Waiting):
            return turn
        # The store may have taken the time.
        if job.latest.is_over():
            self._give_back(job, account, turn)
            return _no_time(account)

        try:
            reply = candidate.hand_over(job.deadline, job.hand_over)
        except BaseException:
            # Of a signal handler. After the hand-over it stays open who has the message.
            if not job.is_handed_over:
                self._give_back(job, account, turn)
            raise
        job.is_handed_over = reply.outcome in ("accepted", "unclear")
        reason = self._note(job, account, reply)
        match reply.outcome:
            case "accepted":
                if turn.state.failures:
                    self._forgive(job, account)
                self._emit("sent", job.id, account, "accepted")
                return _result_of(job, account, reply)
            case "unclear":
                raise MailculvertError(
                    "unknown",
                    f"the message was handed over to {account.name} and the answer was lost ({reason}): "
                    "it may have been sent",
                )
            case "rejected":
                self._give_back(job, account, turn)
                raise MailculvertError("rejected", f"{account.name} refused the message for good: {reason}")
            case "unsuitable":
                self._give_back(job, account, turn)
                return None
            case "deferred":
                self._give_back(job, account, turn)
                candidate.deferred = _Waiting(account.name, _now() + _DEFERRED, f"deferred: {reason}")
                return candidate.deferred
            case "quota" | "throttled" | "auth" | "transient" as outcome:

                def fail(state: State, now: int) -> tuple[State, State]:
                    after = block(state, now, turn.at, len(job.recipients), outcome, reply.retry_after, reason)
                    return after, after

                saved = self._aftermath(job.id, lambda deadline: self._update_state(account, deadline, fail))
                self._emit("account_blocked", job.id, account, outcome, reason)
                state = saved or fail(turn.state, _now())[0]
                return _Waiting(account.name, state.blocked_until, state.blocked_reason, state.is_quota_block)

    def _note(self, job: _Job, account: Account, reply: Reply) -> str:
        """The reason, clean."""
        reason = clean(reply.reason, account.secrets)
        job.attempts.append(Attempt(account.name, account.provider, reply.outcome, reason, datetime.now(UTC)))
        if reply.outcome != "accepted":
            self._emit("attempt_failed", job.id, account, reply.outcome, reason)
        return reason

    # State of an account -----------------------------------------------------------------

    def _state_of(self, account: Account, deadline: Deadline, latest: Deadline | None = None) -> State:
        return self._update_state(account, deadline, lambda state, _: (state, None), latest)

    def _reserve(self, account: Account, job: _Job) -> _Taken | _Waiting | TooLarge | None:
        """``None`` when too little time is left."""
        # Asked once: that the store never lets a change through stays an error of the store.
        is_late = job.latest.is_over()

        def change(state: State, now: int) -> tuple[_Taken | _Waiting | TooLarge | None, State | None]:
            turn = reserve(account.limits, state, now, len(job.recipients))
            match turn:
                case Reserved(after):
                    return (None, None) if is_late else (_Taken(now, after), after)
                case Blocked(until):
                    return _Waiting(account.name, until, state.blocked_reason, state.is_quota_block), None
                case Full(until, limit):
                    return _Waiting(account.name, until, f"the limit of {limit} is reached", True), None
                case TooLarge():
                    return turn, None

        return self._update_state(account, job.deadline, change, job.latest)

    def _give_back(self, job: _Job, account: Account, taken: _Taken) -> None:
        def change(state: State, now: int) -> tuple[None, State]:
            return None, release(state, now, taken.at, len(job.recipients))

        self._aftermath(job.id, lambda deadline: self._update_state(account, deadline, change))

    def _forgive(self, job: _Job, account: Account) -> None:
        def change(state: State, _: int) -> tuple[None, State | None]:
            return None, replace(state, failures=0) if state.failures else None

        self._aftermath(job.id, lambda deadline: self._update_state(account, deadline, change))

    def _update_state(
        self,
        account: Account,
        deadline: Deadline,
        change: Callable[[State, int], tuple[R, State | None]],
        latest: Deadline | None = None,
    ) -> R:
        return self._update(_key_of(account), deadline, _read_state, change, _write_state, latest)

    # Store -------------------------------------------------------------------------------

    def _aftermath(self, identity: str, work: Callable[[Deadline], R]) -> R | None:
        """A write after an answer. It cannot change what has happened to the message, so a failure is only reported."""
        try:
            return work(Deadline(_AFTERMATH))
        except MailculvertError as error:
            self._emit("store_error", identity, reason=str(error))
            return None

    def _update(
        self,
        key: str,
        deadline: Deadline,
        read: Callable[[str | None], D],
        change: Callable[[D, int], tuple[R, D | None]],
        write: Callable[[D], str],
        latest: Deadline | None = None,
    ) -> R:
        """Loads a document, and saves it if ``change`` gives a new one; again and again while others are faster.

        After ``latest`` it does not wait for other threads any more: what is left would not be enough for the store.
        """
        if self._pid != os.getpid():
            # A thread that does not exist in this process may have held one during the fork.
            self._renew_locks()
        lock = self._locks[key]
        # An exception of a signal handler can come at any moment, also right after the lock has been taken.
        try:
            is_mine = lock.acquire(blocking=False) or (latest or deadline).acquire(lock)
            if not is_mine or deadline.is_over():
                raise _NoTurn(
                    "unavailable", "the time was over before it was the turn of this call", retry_at=_moment(_now())
                )
            return self._try_update(key, deadline, read, change, write)
        except _NoTurn:
            raise
        except Exception as error:
            problem = clean(str(error) or type(error).__name__, self._secrets)
        finally:
            # Any other call before `release`, such as `suppress`, would be a moment for a signal.
            try:  # noqa: SIM105
                lock.release()
            except RuntimeError:
                pass  # It was never taken.
        # Out here and without the error itself: drivers put the statement with its values into it, and those hold
        # recipients.
        raise MailculvertError("store", f"the store failed: {problem}")

    def _try_update(
        self,
        key: str,
        deadline: Deadline,
        read: Callable[[str | None], D],
        change: Callable[[D, int], tuple[R, D | None]],
        write: Callable[[D], str],
    ) -> R:
        while True:
            value, version = bounded(partial(self._store.load, key), deadline) or (None, 0)
            result, after = change(read(value), _now())
            if after is None or bounded(partial(self._store.save, key, write(after), version), deadline):
                return result
            time.sleep(random.uniform(0.005, 0.05))  # noqa: S311

    def _emit(
        self,
        kind: EventType,
        identity: str,
        account: Account | None = None,
        outcome: Outcome | None = None,
        reason: str = "",
    ) -> None:
        if self._on_event is None:
            return
        event = Event(
            type=kind,
            id=identity,
            account=account.name if account else None,
            provider=account.provider if account else None,
            outcome=outcome,
            reason=reason,
            at=datetime.now(UTC),
        )
        try:
            self._on_event(event)
        except Exception:
            _log.exception("on_event failed")


def _problem_of(strategy: object, store: object, timeout: object, on_event: object) -> str | None:
    if strategy not in get_args(Strategy):
        return f'"strategy" is not one of {", ".join(get_args(Strategy))}'
    if store is not None and not (callable(getattr(store, "load", None)) and callable(getattr(store, "save", None))):
        return '"store" has no load and save'
    if isinstance(store, type):
        return '"store" is a class: call it'
    is_number = isinstance(timeout, int | float) and not isinstance(timeout, bool)
    if not is_number or not 0 < timeout <= _MAX_TIMEOUT:  # type: ignore[operator]
        return f'"timeout" is not a number of seconds up to {_MAX_TIMEOUT}'
    if on_event is not None and (not callable(on_event) or inspect.iscoroutinefunction(on_event)):
        return '"on_event" is not a plain function'
    return None


def _now() -> int:
    return time.time_ns() // 1_000_000


def _moment(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, UTC)


def _no_time(account: Account) -> _Waiting:
    return _Waiting(account.name, _now(), "not tried, the time was over")


def _key_of(account: Account) -> str:
    return f"account/{account.name}"


def _result_of(job: _Job, account: Account, reply: Reply) -> Result:
    refused = {one.address for one in reply.rejected}
    return Result(
        id=job.id,
        account=account.name,
        provider=account.provider,
        message_id=reply.message_id,
        accepted=tuple(address for address in job.recipients if address not in refused),
        rejected=tuple(Rejection(one.address, clean(one.reason, account.secrets)) for one in reply.rejected),
        attempts=tuple(job.attempts),
        duplicate=False,
    )


# Documents -------------------------------------------------------------------------------


def _parse(text: str) -> dict[str, Any]:
    try:
        document = json.loads(text)
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise ValueError("a stored document is not a JSON object")
    if document.get("v") != 1:
        raise ValueError("a stored document has an unknown version")
    return document


def _is_whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _read_state(text: str | None) -> State:
    if text is None:
        return State()
    match _parse(text):
        case {
            "q": list(slots),
            "d": list(days),
            "blockedUntil": int(until),
            "blockedReason": str(reason),
            "failures": int(failures),
        } if all(isinstance(one, list) and len(one) == 3 and all(map(_is_whole, one)) for one in (*slots, *days)):
            return State(tuple(map(tuple, slots)), tuple(map(tuple, days)), until, reason, failures)
    raise ValueError("the stored state of an account is damaged")


def _write_state(state: State) -> str:
    document = {
        "v": 1,
        "q": state.slots,
        "d": state.days,
        "blockedUntil": state.blocked_until,
        "blockedReason": state.blocked_reason,
        "failures": state.failures,
    }
    return json.dumps(document, separators=(",", ":"))


def _read_keys(text: str | None) -> dict[str, _KeyEntry]:
    if text is None:
        return {}
    keys = _parse(text).get("keys")
    if not isinstance(keys, dict) or not all(map(_is_key_entry, keys.values())):
        raise ValueError("the stored keys are damaged")
    return keys


def _is_key_entry(entry: object) -> bool:
    match entry:
        case {"state": "sending" | "unknown", "at": int(), "fingerprint": str(), "id": str()}:
            return True
        case {"state": "sent", "at": int(), "fingerprint": str(), "id": str(), "result": dict()}:
            return True
    return False


def _write_keys(keys: dict[str, _KeyEntry]) -> str:
    return json.dumps({"v": 1, "keys": keys}, separators=(",", ":"))


def _to_json(result: Result) -> dict[str, Any]:
    document = asdict(result)
    for attempt in document["attempts"]:
        attempt["at"] = attempt["at"].isoformat()
    return document


def _from_json(document: dict[str, Any]) -> Result:
    attempts = tuple(Attempt(**{**one, "at": datetime.fromisoformat(one["at"])}) for one in document["attempts"])
    rejected = tuple(Rejection(**one) for one in document["rejected"])
    return Result(**{**document, "accepted": tuple(document["accepted"]), "rejected": rejected, "attempts": attempts})


# Accounts at work ------------------------------------------------------------------------


def _write(account: Account, letter: Letter, recipients: list[str]) -> _HandOver | str:
    """Writes the request of a message. A text says why this account cannot send it."""
    provider = PROVIDERS[account.provider]
    if len(recipients) > provider.max_recipients:
        return f"it takes at most {provider.max_recipients} recipients"
    mail = letter.mail
    size = sum(len(file.content) for file in mail.attachments)
    size += sum(len(text.encode()) for text in (mail.text, mail.html) if text)
    if provider.max_size is not None and size > provider.max_size:
        return f"it takes at most {provider.max_size} bytes"
    api = provider.api
    if not api:
        server = account.server
        assert server
        content = mime(letter)
        return lambda deadline, on_hand_over: send_smtp(
            account.provider, server, letter.sender.address, recipients, content, deadline, on_hand_over
        )
    draft = api.draft(letter, account)
    if isinstance(draft, str):
        return draft
    request = api.request(draft, account)

    def once(deadline: Deadline, on_hand_over: Callable[[], None]) -> Reply:
        answer = exchange(request, deadline, on_hand_over)
        if isinstance(answer, NoAnswer):
            return Reply("unclear" if answer.is_sent else "transient", answer.reason)
        return api.read(answer, recipients)

    return partial(_again, once) if account.provider == "resend" else once


def _again(once: _HandOver, deadline: Deadline, on_hand_over: Callable[[], None]) -> Reply:
    """Only an acceptance settles an unclear answer: a refusal of the repetition says nothing about the first one."""
    first = once(deadline, on_hand_over)
    if first.outcome != "unclear":
        return first
    for pause in _RESEND_PAUSES:
        if deadline.is_over(pause):
            break
        time.sleep(pause)
        reply = once(deadline, on_hand_over)
        if reply.outcome == "accepted":
            return reply
    return first


def _verify(account: Account, deadline: Deadline) -> tuple[bool, str]:
    api = PROVIDERS[account.provider].api
    if not api:
        assert account.server
        return verify_smtp(account.provider, account.server, deadline)
    answer = exchange(api.request(api.probe(account), account), deadline)
    return (False, answer.reason) if isinstance(answer, NoAnswer) else api.probed(answer)

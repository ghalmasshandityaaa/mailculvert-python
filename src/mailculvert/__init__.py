"""Send email through your own free accounts, within their limits and with failover."""

from ._client import AccountUsage, Event, EventType, LimitUsage, Mailculvert, Result, Verification
from ._config import (
    AccountOptions,
    ApiKeyAccount,
    GmailAccount,
    LimitOptions,
    MailgunAccount,
    MailjetAccount,
    SendgridAccount,
    SmtpAccount,
)
from ._errors import Attempt, ErrorCode, MailculvertError, Outcome
from ._message import Address, Attachment, Message, NamedAddress
from ._quota import Count, Per, Strategy
from ._reply import Rejection
from ._smtp import Security
from ._stores import FileStore, MemoryStore, MySQLStore, PostgresStore, SQLiteStore, Store

__all__ = [
    "AccountOptions",
    "AccountUsage",
    "Address",
    "ApiKeyAccount",
    "Attachment",
    "Attempt",
    "Count",
    "ErrorCode",
    "Event",
    "EventType",
    "FileStore",
    "GmailAccount",
    "LimitOptions",
    "LimitUsage",
    "Mailculvert",
    "MailculvertError",
    "MailgunAccount",
    "MailjetAccount",
    "MemoryStore",
    "Message",
    "MySQLStore",
    "NamedAddress",
    "Outcome",
    "Per",
    "PostgresStore",
    "Rejection",
    "Result",
    "SQLiteStore",
    "Security",
    "SendgridAccount",
    "SmtpAccount",
    "Store",
    "Strategy",
    "Verification",
]

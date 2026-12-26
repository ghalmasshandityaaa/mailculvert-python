"""What is particular to each vendor: limits, requests and the meaning of answers. No I/O."""

from __future__ import annotations

import base64
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from ._errors import SPACE, Outcome
from ._http import Answer, Request
from ._message import File, Letter, Mailbox
from ._mime import header_mailbox, message_id, mime, quoted
from ._quota import Limit
from ._reply import Rejection, Reply

if TYPE_CHECKING:
    from ._config import Account


@dataclass(frozen=True, slots=True)
class Draft:
    """A request without the credentials."""

    path: str
    headers: Mapping[str, str]
    body: bytes | None
    method: Literal["GET", "POST"] = "POST"


class Api(ABC):
    """How one vendor talks HTTP."""

    @abstractmethod
    def base(self, account: Account) -> str: ...

    @abstractmethod
    def sign_in(self, account: Account) -> dict[str, str]: ...

    @abstractmethod
    def draft(self, letter: Letter, account: Account) -> Draft | str:
        """Or why this vendor cannot send the message."""

    @abstractmethod
    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """What a body says that has come as a whole."""

    @abstractmethod
    def probe(self, account: Account) -> Draft:
        """A request that proves the credentials and sends nothing."""

    @abstractmethod
    def probed(self, answer: Answer) -> tuple[bool, str]: ...

    def request(self, draft: Draft, account: Account) -> Request:
        url = (account.base_url or self.base(account)) + draft.path
        return Request(draft.method, url, {**draft.headers, **self.sign_in(account)}, draft.body)

    def read(self, answer: Answer, addresses: list[str]) -> Reply:
        """What the answer to a message says."""
        reply = _by_status(answer) if answer.body is None else self.answer(answer, addresses)
        if reply.outcome == "accepted":
            return reply
        # These can come after the message was taken, whatever the body says.
        if reply.outcome == "unclear" or (answer.status >= 500 and answer.status != 503):
            return Reply("unclear", reply.reason)
        return replace(reply, retry_after=reply.retry_after or _seconds(answer.headers.get("retry-after")))


# Shared --------------------------------------------------------------------------------

_JSON = {"content-type": "application/json"}
_JSON_BOTH = {**_JSON, "accept": "application/json"}
_DAY_IN_SECONDS = 86_400


def _draft(path: str, body: dict[str, Any], headers: Mapping[str, str] = _JSON) -> Draft:
    return Draft(path, headers, json.dumps(body, separators=(",", ":")).encode())


def _given(**fields: Any) -> dict[str, Any]:
    """Without the fields that are ``None`` or an empty list."""
    return {name: value for name, value in fields.items() if value is not None and value != []}


def _basic(username: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _content(file: File) -> str:
    return base64.b64encode(file.content).decode()


def _as_text(mailbox: Mailbox) -> str:
    """``"Name" <a@b.c>``"""
    return f"{quoted(mailbox.name)} <{mailbox.address}>" if mailbox.name else mailbox.address


def _as_object(mailbox: Mailbox) -> dict[str, Any]:
    return _given(email=mailbox.address, name=mailbox.name or None)


def _nameless(mailboxes: Iterable[Mailbox]) -> list[Mailbox]:
    """Names of hidden recipients are given to nobody."""
    return [Mailbox("", mailbox.address) for mailbox in mailboxes]


def _objects(mailboxes: Iterable[Mailbox]) -> list[dict[str, Any]]:
    return [_as_object(mailbox) for mailbox in mailboxes]


def _texts(mailboxes: Iterable[Mailbox]) -> list[str]:
    return [_as_text(mailbox) for mailbox in mailboxes]


def _parse(answer: Answer) -> dict[str, Any]:
    """The body as JSON; an empty object when it is something else, so that every lookup finds nothing."""
    try:
        value = json.loads(answer.body or "")
    except (ValueError, RecursionError):
        return {}
    return _object_in(value)


def _text_in(value: object) -> str:
    return value if isinstance(value, str) else ""


def _object_in(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list_in(value: object) -> list[Any]:
    return [one for one in value if one is not None] if isinstance(value, list) else []


def _objects_in(value: object) -> list[dict[str, Any]]:
    return [_object_in(one) for one in _list_in(value)]


def _whole_in(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _id_in(value: object) -> str:
    """Without the brackets of a Message-ID."""
    return re.sub(r"\A<+|>+\Z", "", _text_in(value).strip())


def _unreadable(answer: Answer) -> Reply:
    return Reply("unclear", f"HTTP {answer.status} with an answer that is not as documented")


def _accepted_as(identity: str, answer: Answer) -> Reply:
    return Reply("accepted", message_id=identity) if identity else _unreadable(answer)


def _accepted_without(identity: str, addresses: Iterable[str], reason: str) -> Reply:
    rejected = tuple(Rejection(address, reason) for address in addresses)
    return Reply("accepted", message_id=identity or None, rejected=rejected)


def _by_status(answer: Answer) -> Reply:
    """For an answer without anything that the vendor documents. Nothing here ends a message."""
    status = answer.status
    if status in (401, 403):
        return Reply("auth", f"HTTP {status}")
    if status == 429:
        return Reply("throttled", f"HTTP {status}")
    if status in (408, 503) or 300 <= status < 400:
        return Reply("transient", f"HTTP {status}")
    if 400 <= status < 500:
        return Reply("unsuitable", f"HTTP {status}")
    return _unreadable(answer)


def _seconds(text: str | None) -> int | None:
    """Whole seconds, at most a day. Zero says nothing: the next request would come at once."""
    if text is None or not re.fullmatch(rf"[{SPACE}]*[0-9]{{1,15}}[{SPACE}]*", text):
        return None
    return min(int(text), _DAY_IN_SECONDS) or None


def _is_same(value: object, address: str) -> bool:
    return _text_in(value).lower() == address.lower()


def _probe_failed(answer: Answer, text: object) -> tuple[bool, str]:
    if answer.status == 200:
        return False, "the answer is not as documented"
    return False, f"HTTP {answer.status} {_text_in(text)}".rstrip()


# Resend --------------------------------------------------------------------------------


class _Resend(Api):
    def base(self, account: Account) -> str:
        return "https://api.resend.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"authorization": f"Bearer {account.api_key}"}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail
        attachments = [
            _given(
                filename=file.filename,
                content=_content(file),
                content_type=file.content_type,
                content_id=file.content_id,
            )
            for file in mail.attachments
        ]
        body = {
            "from": _as_text(letter.sender),
            **_given(
                to=_texts(mail.to),
                cc=_texts(mail.cc),
                bcc=_texts(_nameless(mail.bcc)),
                reply_to=[_as_text(mail.reply_to)] if mail.reply_to else None,
                subject=mail.subject,
                text=mail.text,
                html=mail.html,
                headers=dict(mail.headers) or None,
                attachments=attachments,
            ),
        }
        return _draft("/emails", body, {**_JSON, "idempotency-key": letter.id})

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://resend.com/docs/api-reference/errors>"""
        body = _parse(answer)
        if answer.status == 200:
            return _accepted_as(_text_in(body.get("id")), answer)
        name, message = _text_in(body.get("name")), _text_in(body.get("message"))
        outcome = self._outcome(answer.status, name, message)
        return Reply(outcome, f"HTTP {answer.status} {name}: {message}") if outcome else _by_status(answer)

    @staticmethod
    def _outcome(status: int, name: str, message: str) -> Outcome | None:
        match status, name:
            case 429, "daily_quota_exceeded" | "monthly_quota_exceeded":
                return "quota"
            case 429, "rate_limit_exceeded":
                return "throttled"
            case 400, "validation_error":
                return "auth" if "API key is invalid" in message else "rejected"
            case 401, "validation_error":
                return "auth"
            case (
                (401 | 403),
                "missing_api_key" | "restricted_api_key" | "suspended_api_key" | "invalid_permission",
            ):
                return "auth"
            # The domain is not verified, or the account may write to its owner only.
            case (403, "validation_error") | (422, "invalid_attachment"):
                return "unsuitable"
            case 409, "concurrent_idempotent_requests":
                return "transient"
            # An earlier request had this key and may have been accepted.
            case 409, "invalid_idempotent_request":
                return "unclear"
            case 400, "invalid_idempotency_key":
                return "rejected"
            case (
                422,
                "validation_error" | "invalid_parameter" | "missing_required_field" | "missing_required_parameter",
            ):
                return "rejected"
        return None

    def probe(self, account: Account) -> Draft:
        return Draft("/domains?limit=1", _JSON, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        if answer.status == 200:
            return True, ""
        if answer.status == 401 and body.get("name") == "restricted_api_key":
            return True, "the key may only send, so nothing more was confirmed"
        return _probe_failed(answer, body.get("message"))


# Brevo ---------------------------------------------------------------------------------

# Brevo refuses other files as a wrong parameter, which would end the message for every account.
_BREVO_FILES = (
    ".xlsx .xls .ods .docx .docm .doc .csv .pdf .txt .gif .jpg .jpeg .png .tif .tiff .rtf .bmp .cgm .css .shtml .html "
    ".htm .zip .xml .ppt .pptx .tar .ez .ics .mobi .msg .pub .eps .odt .mp3 .m4a .m4v .wma .ogg .flac .wav .aif .aifc "
    ".aiff .mp4 .mov .avi .mkv .mpeg .mpg .wmv .pkpass .xlsm"
)
_BREVO_NAME = 70


class _Brevo(Api):
    def base(self, account: Account) -> str:
        return "https://api.brevo.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"api-key": account.api_key}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail
        named = [letter.sender, *mail.to, *mail.cc, *([mail.reply_to] if mail.reply_to else [])]
        if any(len(mailbox.name) > _BREVO_NAME for mailbox in named):
            return f"Brevo takes names of at most {_BREVO_NAME} characters"
        if any(file.content_id is not None for file in mail.attachments):
            return "Brevo takes no inline files"
        if not all(file.filename.lower().endswith(tuple(_BREVO_FILES.split())) for file in mail.attachments):
            return "Brevo does not take a file with this extension"
        # They tell Brevo how to send.
        if any(name.lower() in ("sender.ip", "idempotencykey") for name, _ in mail.headers):
            return "Brevo reserves a header of the message"
        body = _given(
            sender=_as_object(letter.sender),
            to=_objects(mail.to),
            cc=_objects(mail.cc),
            bcc=_objects(_nameless(mail.bcc)),
            replyTo=_as_object(mail.reply_to) if mail.reply_to else None,
            subject=mail.subject,
            textContent=mail.text,
            htmlContent=mail.html,
            attachment=[{"name": file.filename, "content": _content(file)} for file in mail.attachments],
            headers=dict(mail.headers) or None,
        )
        return _draft("/v3/smtp/email", body, _JSON_BOTH)

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://developers.brevo.com/docs/how-it-works>, <https://developers.brevo.com/reference/send-transac-email>"""
        body = _parse(answer)
        if answer.status == 201:
            return _accepted_as(_id_in(body.get("messageId")), answer)
        code, message = _text_in(body.get("code")), _text_in(body.get("message"))
        reason = f"HTTP {answer.status} {code}: {message}"
        if answer.status == 429:
            return Reply("throttled", reason, retry_after=_seconds(answer.headers.get("x-sib-ratelimit-reset")))
        if not code or not 400 <= answer.status < 500:
            return _by_status(answer)
        return Reply(self._outcome(code, message), reason)

    @staticmethod
    def _outcome(code: str, message: str) -> Outcome:
        match code:
            case (
                "unauthorized"
                | "api-key not found"
                | "Authentication failed"
                | "permission_denied"
                | "account_under_validation"
            ):
                return "auth"
            case "not_enough_credits" | "Insufficient credits":
                return "quota"
            case "duplicate_request":
                return "throttled"
            # An earlier request may have been accepted.
            case "Request already processed":
                return "unclear"
            case "invalid_parameter" | "missing_parameter" | "out_of_range" | "bad_request":
                return "unsuitable" if "sender" in message.lower() else "rejected"
        return "unsuitable"

    def probe(self, account: Account) -> Draft:
        return Draft("/v3/account", _JSON_BOTH, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        if answer.status == 200 and isinstance(body.get("plan"), list):
            return True, ""
        return _probe_failed(answer, body.get("message"))


# Mailjet -------------------------------------------------------------------------------


def _mailjet_box(mailbox: Mailbox) -> dict[str, Any]:
    return _given(Email=mailbox.address, Name=mailbox.name or None)


def _mailjet_file(file: File) -> dict[str, Any]:
    return _given(
        ContentType=file.content_type,
        Filename=file.filename,
        Base64Content=_content(file),
        ContentID=file.content_id,
    )


class _Mailjet(Api):
    def base(self, account: Account) -> str:
        return "https://api.mailjet.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"authorization": _basic(account.api_key, account.secret_key)}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail
        message = _given(
            From=_mailjet_box(letter.sender),
            To=[_mailjet_box(mailbox) for mailbox in mail.to],
            Cc=[_mailjet_box(mailbox) for mailbox in mail.cc],
            Bcc=[_mailjet_box(mailbox) for mailbox in _nameless(mail.bcc)],
            ReplyTo=_mailjet_box(mail.reply_to) if mail.reply_to else None,
            Subject=mail.subject,
            TextPart=mail.text,
            HTMLPart=mail.html,
            Headers=dict(mail.headers) or None,
            InlinedAttachments=[_mailjet_file(file) for file in mail.attachments if file.content_id is not None],
            Attachments=[_mailjet_file(file) for file in mail.attachments if file.content_id is None],
        )
        return _draft("/v3.1/send", {"Messages": [message]})

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """Every entry is read, whatever the status: an error can hold messages that were sent."""
        body = _parse(answer)
        entries = _objects_in(body.get("Messages"))
        sent = [entry for entry in entries if entry.get("Status") == "success"]
        why = self._reason(answer.status, entries, body)
        if sent:
            listed = [one for entry in sent for field in ("To", "Cc", "Bcc") for one in _objects_in(entry.get(field))]
            identity = next((found for one in listed if (found := self._id_in(one.get("MessageID")))), "")
            if answer.status == 200 and len(sent) == len(entries):
                return _accepted_as(identity, answer)
            left = [address for address in addresses if not any(_is_same(one.get("Email"), address) for one in listed)]
            # It says "sent" and names nobody whom we know.
            if len(left) == len(addresses):
                return _unreadable(answer)
            return _accepted_without(identity, left, why.reason if why else "not sent")
        if answer.status == 429:
            return Reply("throttled", f"HTTP 429 {_text_in(body.get('ErrorMessage'))}")
        if why and (answer.status == 200 or 400 <= answer.status < 500):
            return why
        return _by_status(answer)

    @staticmethod
    def _id_in(value: object) -> str:
        """A number of 64 bits, or text."""
        number = _whole_in(value)
        return _text_in(value) if number is None else str(number)

    @classmethod
    def _reason(cls, status: int, entries: list[dict[str, Any]], body: dict[str, Any]) -> Reply | None:
        # An error of the whole request has its fields at the top.
        errors = [*(error for entry in entries for error in _objects_in(entry.get("Errors"))), body]
        replies = [
            Reply(cls._outcome(status, code), f"HTTP {status} {code}: {_text_in(error.get('ErrorMessage'))}")
            for error in errors
            if (code := _text_in(error.get("ErrorCode")))
        ]
        return _deciding(replies)

    @staticmethod
    def _outcome(status: int, code: str) -> Outcome:
        """<https://dev.mailjet.com/docs/email-api/send-api-v31/send-api-errors>"""
        if code in ("mj-0001", "mj-0015"):
            return "auth"
        if code in ("send-0006", "send-0007", "send-0008"):
            return "unsuitable"
        if re.fullmatch(r"mj-00(?:0[23457]|1[23])|send-00(?:0[34]|1[026])", code):
            return "rejected"
        return "auth" if status in (401, 403) else "unsuitable"

    def probe(self, account: Account) -> Draft:
        return Draft("/v3/REST/sender", _JSON, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        if answer.status == 200 and isinstance(body.get("Data"), list):
            return True, ""
        return _probe_failed(answer, body.get("ErrorMessage"))


def _deciding(replies: list[Reply]) -> Reply | None:
    """A reason that does not end the message wins over one that does."""
    return next((reply for reply in replies if reply.outcome != "rejected"), replies[0] if replies else None)


# SMTP2GO -------------------------------------------------------------------------------


class _Smtp2go(Api):
    def base(self, account: Account) -> str:
        return "https://api.smtp2go.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"x-smtp2go-api-key": account.api_key}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail

        def file(one: File, name: str) -> dict[str, str]:
            return {"filename": name, "fileblob": _content(one), "mimetype": one.content_type}

        # A value in JSON is one line.
        reply_to = [("Reply-To", header_mailbox(mail.reply_to).replace("\r\n", ""))] if mail.reply_to else []
        body = _given(
            sender=_as_text(letter.sender),
            to=_texts(mail.to),
            cc=_texts(mail.cc),
            bcc=_texts(_nameless(mail.bcc)),
            subject=mail.subject,
            text_body=mail.text,
            html_body=mail.html,
            custom_headers=[{"header": name, "value": value} for name, value in (*reply_to, *mail.headers)],
            attachments=[file(one, one.filename) for one in mail.attachments if one.content_id is None],
            # The HTML shows them by their file name.
            inlines=[file(one, one.content_id) for one in mail.attachments if one.content_id is not None],
            # Otherwise the answer leaves out what failed.
            fastaccept=False,
        )
        return _draft("/v3/email/send", body, _JSON_BOTH)

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://developers.smtp2go.com/docs/response-codes>. A 200 can report failures."""
        body = _parse(answer)
        # The documented errors come with and without `data` around them.
        inner = body.get("data")
        data = _object_in(inner) if isinstance(inner, dict | list) else body
        if answer.status == 200:
            succeeded, failed = _whole_in(data.get("succeeded")), _whole_in(data.get("failed"))
            if succeeded is None or failed is None:
                return _unreadable(answer)
            has_failed = failed > 0 or bool(_list_in(data.get("failures")))
            if succeeded > 0 and not has_failed:
                return Reply("accepted", message_id=_text_in(data.get("email_id")) or None)
            if succeeded != 0 or not has_failed:
                return _unreadable(answer)
            text = json.dumps(data.get("failures") or [], ensure_ascii=False, separators=(",", ":"))
            return Reply(self._outcome(text, addresses), f"HTTP 200 failed: {text}")
        code = _text_in(data.get("error_code")).replace("E_ApiResponseCodes.", "", 1)
        error = _text_in(data.get("error"))
        if answer.status in (401, 429) or not code or not 400 <= answer.status < 500:
            return _by_status(answer)
        reason = f"HTTP {answer.status} {code}: {error}"
        if code == "ENDPOINT_PERMISSION_DENIED":
            return Reply("auth", reason)
        if code == "NON_VALIDATING_IN_PAYLOAD":
            return Reply("rejected", reason)
        return Reply(self._outcome(error, addresses), reason)

    @staticmethod
    def _outcome(text: str, addresses: list[str]) -> Outcome:
        """The documented SMTP texts, which the API may repeat:
        <https://support.smtp2go.com/hc/en-gb/articles/13990494697369>
        """
        lower = text.lower()

        def says(*words: str) -> bool:
            return any(word in lower for word in words)

        if says("monthly email allowance", "allowance is exhausted"):
            return "quota"
        if says("exceeded the allowed sending", "rate limit", "ratelimit", "too many"):
            return "throttled"
        if says("relay access denied", "not allowed to send", "ip allow list"):
            return "auth"
        if says("not verified", "allowed list", "banned list", "allow list"):
            return "unsuitable"
        # Which of several it is about, nobody says.
        if says("unroutable domain", "asked not to receive") and len(addresses) == 1:
            return "rejected"
        return "unsuitable"

    def probe(self, account: Account) -> Draft:
        return Draft("/v3/api_keys/permissions", _JSON_BOTH, b"{}")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        data = _parse(answer).get("data")
        if answer.status != 200 or not isinstance(data, list):
            return _probe_failed(answer, _object_in(data).get("error"))
        may_send = any(_text_in(path).startswith("/email/") for path in data)
        return may_send, "" if may_send else "the key may not send email"


# MailerSend ----------------------------------------------------------------------------


class _Mailersend(Api):
    def base(self, account: Account) -> str:
        return "https://api.mailersend.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"authorization": f"Bearer {account.api_key}"}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail
        if not mail.subject:
            return "MailerSend needs a subject"
        attachments = [
            _given(
                filename=file.filename,
                content=_content(file),
                disposition="attachment" if file.content_id is None else "inline",
                id=file.content_id,
            )
            for file in mail.attachments
        ]
        body = {
            "from": _as_object(letter.sender),
            **_given(
                to=_objects(mail.to),
                cc=_objects(mail.cc),
                bcc=_objects(_nameless(mail.bcc)),
                reply_to=_as_object(mail.reply_to) if mail.reply_to else None,
                subject=mail.subject,
                text=mail.text,
                html=mail.html,
                attachments=attachments,
                headers=[{"name": name, "value": value} for name, value in mail.headers],
            ),
        }
        return _draft("/v1/email", body)

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://developers.mailersend.com/api/v1/email>. A 202 can mean that nobody gets the message."""
        body = _parse(answer)
        if answer.status == 202:
            warnings = _objects_in(body.get("warnings"))
            if any(one.get("type") == "ALL_SUPPRESSED" for one in warnings):
                return Reply("rejected", "HTTP 202 ALL_SUPPRESSED: every recipient is on the suppression list")
            identity = answer.headers.get("x-message-id", "")
            if not identity:
                return _unreadable(answer)
            suppressed = [
                recipient
                for one in warnings
                if one.get("type") == "SOME_SUPPRESSED"
                for recipient in _objects_in(one.get("recipients"))
            ]
            left = [address for address in addresses if any(_is_same(one.get("email"), address) for one in suppressed)]
            return _accepted_without(identity, left, "SOME_SUPPRESSED")
        errors = body.get("errors")
        lists = errors.values() if isinstance(errors, dict) else _list_in(errors)
        texts = [text for one in lists for text in _list_in(one) if isinstance(text, str)]
        message = _text_in(body.get("message"))
        if not texts and "MS4" in message:
            texts = [message]
        said = _deciding([Reply(self._outcome(text), f"HTTP {answer.status} {text}") for text in texts])
        if said:
            return said
        # Maintenance.
        return Reply("transient", "HTTP 421") if answer.status == 421 else _by_status(answer)

    @staticmethod
    def _outcome(text: str) -> Outcome:
        """<https://developers.mailersend.com/general>. The code is at the end of a text, as ``#MS42207``."""
        found = re.search("MS4[0-9]*", text)
        code = found[0] if found else ""
        if code == "MS42903":
            return "throttled"
        if code in ("MS42901", "MS42204", "MS42222", "MS42242"):
            return "quota"
        if re.fullmatch("MS4030[1-5]", code):
            return "auth"
        if re.fullmatch("MS422(?:0[1289]|1[15]|2[78])", code):
            return "rejected"
        return "unsuitable"

    def probe(self, account: Account) -> Draft:
        return Draft("/v1/api-quota", _JSON, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        numbers = (_whole_in(body.get("remaining")), _whole_in(body.get("quota")))
        if answer.status == 200 and None not in numbers:
            return True, ""
        if answer.status == 403 and "MS40301" in _text_in(body.get("message")):
            return True, "the token may not read the quota, so it was not confirmed that it may send"
        return _probe_failed(answer, body.get("message"))


# Postmark ------------------------------------------------------------------------------

_POSTMARK_PART = 5_000_000
_POSTMARK_SUBJECT = 2000


def _names(text: str, address: str) -> bool:
    """Whether the text about inactive recipients names this address."""
    return any(_is_same(word.rstrip("."), address) for word in re.split(rf"""[{SPACE},:;<>()'"]+""", text))


class _Postmark(Api):
    def base(self, account: Account) -> str:
        return "https://api.postmarkapp.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"x-postmark-server-token": account.api_key}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail
        parts = [text for text in (mail.text, mail.html) if text is not None]
        if len(mail.subject) > _POSTMARK_SUBJECT or any(len(text.encode()) > _POSTMARK_PART for text in parts):
            return "the subject or the text is too long for Postmark"

        def joined(mailboxes: Iterable[Mailbox]) -> str | None:
            return ", ".join(_texts(mailboxes)) or None

        attachments = [
            _given(
                Name=file.filename,
                Content=_content(file),
                ContentType=file.content_type,
                ContentID=f"cid:{file.content_id}" if file.content_id is not None else None,
            )
            for file in mail.attachments
        ]
        body = _given(
            From=_as_text(letter.sender),
            To=joined(mail.to),
            Cc=joined(mail.cc),
            Bcc=joined(_nameless(mail.bcc)),
            ReplyTo=_as_text(mail.reply_to) if mail.reply_to else None,
            Subject=mail.subject,
            TextBody=mail.text,
            HtmlBody=mail.html,
            Headers=[{"Name": name, "Value": value} for name, value in mail.headers],
            Attachments=attachments,
            MessageStream="outbound",
        )
        return _draft("/email", body, _JSON_BOTH)

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://postmarkapp.com/developer/api/overview>"""
        body = _parse(answer)
        code, message = _whole_in(body.get("ErrorCode")), _text_in(body.get("Message"))
        if answer.status == 200 and code == 0:
            identity = _text_in(body.get("MessageID"))
            if not identity or "inactive addresses" not in message:
                return _accepted_as(identity, answer)
            left = [address for address in addresses if _names(message, address)]
            # Somebody is left out, and nobody can tell who.
            return _accepted_without(identity, left, "inactive") if left else _unreadable(answer)
        if answer.status in (413, 415, 429):
            return _by_status(answer)
        outcome = self._outcome(code, message, addresses)
        return Reply(outcome, f"HTTP {answer.status} {code}: {message}") if outcome else _by_status(answer)

    @staticmethod
    def _outcome(code: int | None, message: str, addresses: list[str]) -> Outcome | None:
        match code:
            case 10 | 422 | 1480:
                return "auth"
            case 100:
                return "transient"
            # Nothing was sent to anybody. Without the inactive ones another account may send it.
            case 406:
                is_all = len(addresses) == 1 or all(_names(message, address) for address in addresses)
                return "rejected" if is_all else "unsuitable"
            case 300 | 402 | 403 | 410:
                return "rejected"
            # A file type, an account that is not approved, a stream.
            case 411 | 412 | 413 | 1235 | 1236:
                return "unsuitable"
        return None

    def probe(self, account: Account) -> Draft:
        return Draft("/server", _JSON_BOTH, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        if answer.status != 200 or not isinstance(body.get("SmtpApiActivated"), bool):
            return _probe_failed(answer, body.get("Message"))
        is_sandbox = body.get("DeliveryType") == "Sandbox"
        return True, "this is a sandbox server, it delivers nothing" if is_sandbox else ""


# Mailgun -------------------------------------------------------------------------------


class _Mailgun(Api):
    def base(self, account: Account) -> str:
        return "https://api.eu.mailgun.net" if account.region == "eu" else "https://api.mailgun.net"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"authorization": _basic("api", account.api_key)}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        """MIME, whose recipients are fields of their own: hidden ones are only there."""
        boundary = f"mailculvert-{letter.id}"
        fields = "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="to"\r\n\r\n{address}\r\n'
            for address in letter.mail.recipients
        )
        file = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="message"; filename="message.mime"\r\n'
            "Content-Type: message/rfc822\r\n\r\n"
        )
        return Draft(
            f"/v3/{account.domain}/messages.mime",
            {"content-type": f"multipart/form-data; boundary={boundary}"},
            (fields + file).encode() + mime(letter) + f"\r\n--{boundary}--\r\n".encode(),
        )

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://documentation.mailgun.com/docs/mailgun/api-reference/send/mailgun>"""
        body = _parse(answer)
        if answer.status == 200:
            return _accepted_as(_id_in(body.get("id")), answer)
        message = body.get("message")
        is_json = isinstance(message, str)
        # A 401 is text and not JSON.
        text = _text_in(message) if is_json else answer.body or ""
        outcome = self._outcome(answer.status, is_json, text, addresses)
        return Reply(outcome, f"HTTP {answer.status} {text}") if outcome else _by_status(answer)

    @staticmethod
    def _outcome(status: int, is_json: bool, text: str, addresses: list[str]) -> Outcome | None:
        if status in (420, 429):
            return "throttled"
        if status in (400, 403) and ("authorized recipients" in text or "not allowed to send" in text):
            return "unsuitable"
        if status in (401, 403):
            return "auth"
        if status == 400 and is_json:
            # The answer does not say which of several it is.
            is_one_of_many = "'to' parameter is not a valid address" in text and len(addresses) > 1
            return "unsuitable" if is_one_of_many else "rejected"
        return "unsuitable" if status == 404 and is_json else None

    def probe(self, account: Account) -> Draft:
        return Draft(f"/v4/domains/{account.domain}", {}, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        state = _object_in(body.get("domain")).get("state") if answer.status == 200 else None
        if state == "active":
            return True, ""
        if state == "unverified":
            return True, "the domain is not verified"
        if state == "disabled":
            return False, "Mailgun has disabled the domain"
        if answer.status == 403:
            return True, "the key may not read the domain, so nothing more was confirmed"
        return _probe_failed(answer, body.get("message") or answer.body)


# SendGrid ------------------------------------------------------------------------------


def _sendgrid_text(body: dict[str, Any]) -> str:
    return "; ".join(text for error in _objects_in(body.get("errors")) if (text := _text_in(error.get("message"))))


class _Sendgrid(Api):
    def base(self, account: Account) -> str:
        return "https://api.eu.sendgrid.com" if account.region == "eu" else "https://api.sendgrid.com"

    def sign_in(self, account: Account) -> dict[str, str]:
        return {"authorization": f"Bearer {account.api_key}"}

    def draft(self, letter: Letter, account: Account) -> Draft | str:
        mail = letter.mail
        if not mail.subject:
            return "SendGrid needs a subject"
        # The plain text comes first.
        texts = [
            {"type": kind, "value": text}
            for kind, text in (("text/plain", mail.text), ("text/html", mail.html))
            if text
        ]
        if not texts:
            return "SendGrid needs a text"
        if any(name.lower() in ("x-sg-id", "x-sg-eid") for name, _ in mail.headers):
            return "SendGrid reserves a header of the message"
        if any(not file.content or ";" in file.filename or "," in file.filename for file in mail.attachments):
            return "SendGrid takes no empty files and no ; or , in their names"
        attachments = [
            _given(
                content=_content(file),
                type=file.content_type,
                filename=file.filename,
                disposition="attachment" if file.content_id is None else "inline",
                content_id=file.content_id,
            )
            for file in mail.attachments
        ]
        body = {
            "personalizations": [_given(to=_objects(mail.to), cc=_objects(mail.cc), bcc=_objects(_nameless(mail.bcc)))],
            "from": _as_object(letter.sender),
            **_given(
                reply_to=_as_object(mail.reply_to) if mail.reply_to else None,
                subject=mail.subject,
                content=texts,
                headers={**dict(mail.headers), "Message-ID": message_id(letter)},
                attachments=attachments,
            ),
        }
        return _draft("/v3/mail/send", body, _JSON_BOTH)

    def answer(self, answer: Answer, addresses: list[str]) -> Reply:
        """<https://support.sendgrid.com/hc/en-us/articles/18322114821403>"""
        if answer.status == 202:
            return _accepted_as(answer.headers.get("x-message-id", ""), answer)
        text = _sendgrid_text(_parse(answer))
        outcome = self._outcome(answer.status, text.lower()) if text else None
        return Reply(outcome, f"HTTP {answer.status} {text}") if outcome else _by_status(answer)

    @staticmethod
    def _outcome(status: int, text: str) -> Outcome | None:
        match status:
            case 400 | 406:
                return "rejected"
            case 401:
                return "quota" if "maximum credits exceeded" in text else "auth"
            case 403:
                if "verified sender identity" in text:
                    return "unsuitable"
                return "throttled" if "temporar" in text or "too many bad requests" in text else "auth"
            case 413 | 451:
                return "unsuitable"
            case 429:
                return "throttled"
        return None

    def probe(self, account: Account) -> Draft:
        return Draft("/v3/scopes", _JSON_BOTH, None, "GET")

    def probed(self, answer: Answer) -> tuple[bool, str]:
        body = _parse(answer)
        scopes = body.get("scopes")
        if answer.status != 200 or not isinstance(scopes, list):
            return _probe_failed(answer, _sendgrid_text(body))
        may_send = "mail.send" in scopes
        return may_send, "" if may_send else "the key lacks the scope mail.send"


# Table ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Provider:
    limits: tuple[Limit, ...]
    """Of the free plan."""
    api: Api | None = None
    """Without one it is SMTP."""
    required: tuple[str, ...] = ("api_key",)
    optional: tuple[str, ...] = ("base_url",)
    max_recipients: int = 50
    max_size: int | None = None
    """Bytes of texts and files. What is larger for sure is not even tried."""
    regions: tuple[str, ...] = ()


# Windows roll where the vendor does not say when it counts anew: a rolling day is never more than a calendar day.
PROVIDERS: dict[str, Provider] = {
    "gmail": Provider((Limit(500, "24h"),), required=("username", "password"), optional=(), max_size=35_882_577),
    "resend": Provider((Limit(100, "day"), Limit(3000, "month")), _Resend(), max_size=40_000_000),
    "brevo": Provider((Limit(300, "24h"),), _Brevo(), max_size=20_000_000),
    "mailjet": Provider(
        (Limit(200, "24h"), Limit(6000, "31d")), _Mailjet(), required=("api_key", "secret_key"), max_size=15_000_000
    ),
    "smtp2go": Provider((Limit(200, "24h"), Limit(1000, "31d")), _Smtp2go(), max_size=50_000_000),
    "mailersend": Provider(
        (Limit(100, "day", "messages"), Limit(500, "month", "messages")),
        _Mailersend(),
        max_recipients=10,
        max_size=25_000_000,
    ),
    "postmark": Provider((Limit(100, "31d"),), _Postmark(), max_size=10_000_000),
    "mailgun": Provider(
        (Limit(100, "24h"),),
        _Mailgun(),
        required=("api_key", "domain"),
        optional=("region", "base_url"),
        max_size=25_000_000,
        regions=("us", "eu"),
    ),
    "sendgrid": Provider(
        (Limit(100, "24h"),),
        _Sendgrid(),
        optional=("region", "base_url"),
        max_size=30_000_000,
        regions=("global", "eu"),
    ),
    "smtp": Provider((), required=("host", "port"), optional=("username", "password", "security")),
}

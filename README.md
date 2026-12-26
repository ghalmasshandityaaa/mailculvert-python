# mailculvert

Send email from Python through your own free accounts. The library counts what each account has sent, stays below its limits, and goes on with the next account when one is full or fails.

- **No server and no queue.** It runs inside your application and has no dependencies.
- **Limits hold** across threads, processes, restarts and crashes.
- **Nothing is sent twice.** When an answer is lost, the library does not guess: it tells you that the message may have been sent.

> The providers were tested against local servers that answer as documented, not yet against the real services.

## Install

Needs Python 3.11 or newer.

```sh
pip install mailculvert
```

## Use

```python
from mailculvert import Mailculvert

mailculvert = Mailculvert(
    [
        {
            "provider": "gmail",
            "username": config.gmail_user,
            "password": config.gmail_app_password,
            "from": "My App <me@gmail.com>",
        },
        {"provider": "resend", "api_key": config.resend_key, "from": "My App <hi@example.com>"},
    ]
)

mailculvert.send(to="ann@example.net", subject="Hello", text="Hi Ann")
```

Make one `Mailculvert` and use it everywhere. Threads can share it, and so can the processes of a server that forks, such as gunicorn, but [not a pool of database connections](#stores). There is nothing to close.

The library never reads environment variables or files for its configuration. Your application has its own names for these values and passes them in. A missing, empty or unknown field is an error at once, and names the field. For the same reason `HTTPS_PROXY` has no effect.

### FastAPI

```python
@app.post("/welcome")
async def welcome() -> None:
    await mailculvert.asend(to="ann@example.net", subject="Welcome", html="<p>Hi Ann</p>")
```

`asend`, `ausage` and `averify` do the same as `send`, `usage` and `verify`, in a thread of the event loop's default executor.

That executor has few threads (5 on one CPU), and the event loop needs them for its DNS lookups too. While providers hang, everything that needs one waits, and `timeout` begins only when a thread is free. If you send more than now and then, give the mail threads of its own:

```python
mail_threads = ThreadPoolExecutor(20)

send = partial(mailculvert.send, to="ann@example.net", subject="Welcome", html="<p>Hi Ann</p>")
await asyncio.get_running_loop().run_in_executor(mail_threads, send)
```

**Cancelling the task does not stop the message.** A message that is on its way may still go out. It is counted and its idempotency key keeps the result, but only `on_event` hears of it. When the event loop ends, `asyncio.run` waits for it.

### Django

```python
# mail.py
from django.conf import settings
from django.db import connection
from mailculvert import Mailculvert, PostgresStore  # or MySQLStore

mailculvert = Mailculvert(settings.MAIL_ACCOUNTS, store=PostgresStore(lambda: connection.copy()))
```

`connection.copy()` opens a connection of its own. The count must not disappear when a request rolls its transaction back.

### Message

| Argument | |
|---|---|
| `to`, `cc`, `bcc` | One address or a list, 50 in all. `"a@b.c"`, `"Name <a@b.c>"` or `{"name": ..., "address": ...}` |
| `subject`, `text`, `html` | `text` or `html` or both |
| `reply_to`, `headers` | |
| `attachments` | `[{"filename": ..., "content": ...}]` with `str` or `bytes`, 25 MB in all. `content_type` is optional. With a `content_id` the HTML can show it: `<img src="cid:logo">` |
| `from_` | Only accounts that may send as this address are used |
| `accounts` | Use only the accounts with these names |
| `idempotency_key` | The same key is sent once within 24 hours. For that time the store keeps the result, with the addresses of the recipients |

`from` is a reserved word of Python, so the argument is `from_`. In a dict it is `"from"`, and `send(**message)` takes that as well; the type is `Message`. Leave out what you do not need: `None` is an error.

`send` returns a `Result` with `id`, `account`, `provider`, `message_id`, `accepted`, `rejected`, `attempts` and `duplicate`. `rejected` lists recipients that the provider refused while it took the others.

`attempts` says how each account that was tried did. Its `outcome` is one of:

| `outcome` | Meaning | The account then |
|---|---|---|
| `accepted` | The provider took the message | |
| `quota`, `throttled`, `auth`, `transient` | Its limit is reached, it was too fast, the credentials are wrong, it cannot be reached or has a problem | rests for a while |
| `deferred` | An SMTP server refuses a recipient for now, for example because its mailbox is full. Nobody got the message through this account | goes on with other messages |
| `unsuitable` | It cannot send this message | goes on with other messages |
| `rejected` | The message or every recipient is wrong for all accounts | goes on with other messages |
| `unclear` | The answer was lost | goes on with other messages |

### Options

| Option | Default | |
|---|---|---|
| `accounts` | | In order of preference |
| `strategy` | `"priority"` | `"priority"`: the order of the list. `"round_robin"`: the fewest messages in the last 24 hours, divided by `weight`. `"least_used"`: the most room below the limits |
| `store` | `FileStore()` | See [Stores](#stores) |
| `timeout` | `60` | Seconds for a whole `send`. A short rate limit is waited for within this time. In the last 5 seconds (or the last half, if that is less) no account gets the message any more. What is written to the store after an answer is not part of it: a store that hangs can add up to 10 seconds for each write |
| `on_event` | | Is called with an `Event`: `type`, `id`, `account`, `provider`, `outcome`, `reason`, `at`. `type` is `sent`, `attempt_failed`, `account_blocked`, `failed` or `store_error`. Never holds recipients, content or credentials. `send` waits for it |

Python cannot stop a DNS lookup that hangs. `send` goes on without it in time, and the lookup ends by itself in a thread that is left behind.

### Other calls

- `usage()`: what each account has used, what is left and when it comes back
- `verify()`: signs in to each account and sends nothing

All moments are `datetime` in UTC.

## Providers

The limits are those of the free plans. Set `limits` if yours differ.

| `provider` | Fields | Limits, in recipients |
|---|---|---|
| `gmail` | `username`, `password` (an [app password](https://support.google.com/accounts/answer/185833)) | 500 in 24 hours |
| `resend` | `api_key` | 100 a day, 3000 a month |
| `brevo` | `api_key` | 300 in 24 hours |
| `mailjet` | `api_key`, `secret_key` | 200 in 24 hours, 6000 in 31 days |
| `smtp2go` | `api_key` | 200 in 24 hours, 1000 in 31 days |
| `mailersend` | `api_key` | 100 messages a day, 500 a month; at most 10 recipients each |
| `postmark` | `api_key` (the server token) | 100 in 31 days |
| `mailgun` | `api_key`, `domain`, `region` (`us` or `eu`) | 100 in 24 hours |
| `sendgrid` | `api_key`, `region` (`global` or `eu`) | 100 in 24 hours (trial) |
| `smtp` | `host`, `port`, `username`, `password`, `security` | none |

Every account also takes:

| Field | |
|---|---|
| `from` | Required. The sender that the provider has verified |
| `senders` | More addresses, or `"@example.com"`, that this account may send as |
| `name` | Its name in results, events and the store. Needed when two accounts have the same provider |
| `limits` | `[{"max": 100, "per": "day", "count": "recipients"}]`. `per`: `hour`, `day`, `month` (UTC), `24h`, `31d` (rolling). `count`: `recipients` or `messages`. `[]` for no limit |
| `weight` | For `round_robin` |
| `base_url` | For HTTP providers: another scheme and host, for tests and regional hosts |

- **Free hosts often block SMTP** (Render, Railway and others). `gmail` and `smtp` need it, all others use HTTPS.
- For `smtp`, `security` is `tls` (default for port 465) or `starttls` (default otherwise, and required then). `none` works for `localhost` only.
- Mail that you send with the same account from elsewhere is not counted here.
- Brevo takes only [some types of files](https://developers.brevo.com/reference/send-transac-email) and no inline ones. Such a message goes to another account.

## Stores

The store holds the counts of each account. If you use idempotency keys, it also holds a hash of each key and the result of its message, with the addresses of the recipients, for 24 hours. **All applications that use one account must share one store**, or they exceed its limits together.

| Where you run | Store |
|---|---|
| One machine with a disk that stays | Nothing to do: files in `.mailculvert` below the working directory, or `FileStore("/var/lib/my-app/mail")`, or `SQLiteStore("/var/lib/my-app/mail.db")`, best a file of its own |
| A free host or serverless, whose disk is wiped; several machines | `PostgresStore(...)` or `MySQLStore(...)` |
| Tests | `MemoryStore()`. It forgets everything on a restart, and each process counts alone |

Give `PostgresStore` and `MySQLStore` what you have already:

```python
PostgresStore(ConnectionPool(url, check=ConnectionPool.check_connection))  # psycopg_pool
PostgresStore(lambda: psycopg.connect(url))  # psycopg, psycopg2
MySQLStore(lambda: pymysql.connect(host=..., user=..., password=..., database=...))  # pymysql, mysqlclient
PostgresStore(engine.raw_connection)  # SQLAlchemy, also for MySQLStore
```

- The function must open a connection or take an unused one from a pool. **The store commits on it and closes it**, so never return one that your application is using.
- A pool can hold connections that the server has closed in the meantime, and then nothing is sent. Let the pool check them: `check=ConnectionPool.check_connection` in `psycopg_pool`, `pool_pre_ping=True` in SQLAlchemy.
- **Never share a pool across a fork** (`gunicorn --preload`, `multiprocessing`): the processes would use the same connections, and messages fail with `store`. Open the pool in each process, or call `engine.dispose(close=False)` of SQLAlchemy there first. A function that opens a connection each time has no such problem.
- With `SQLiteStore` on a file of your application, do not call `send` inside an open write transaction: it fails with `database is locked`.
- The table `mailculvert_state` is created if it is missing; `table="other_name"` chooses another name.
- `FileStore` works on **local disks only**, not on network disks (NFS, SMB) or synchronised folders. Several processes, and containers that share a local volume, can use one directory. Keep it out of what your web server publishes.
- When the store cannot be read or written, nothing is sent.
- A store of your own has two methods, `load` and `save`; the protocol `Store` says what they promise.

## Errors

`send` raises a `MailculvertError` with `code`, `message`, `attempts` and `retry_at`, which can be `None`.

| `code` | Meaning | Was it sent? |
|---|---|---|
| `invalid_config`, `invalid_message` | A mistake in the call | no |
| `rejected` | Refused for good, by a provider or by every account | no |
| `quota_exhausted` | Every usable account is at its limit. `retry_at` says when one is free | no |
| `unavailable` | All accounts failed, are blocked or refuse a recipient for now. `retry_at` says when to try again | no |
| `unknown` | The message was handed over and the answer was lost | **maybe**. The library never sends it again by itself |
| `in_progress` | The same idempotency key is being sent now | by the other call |
| `idempotency_conflict` | The same key was used for other content | no |
| `store` | The store cannot be read or written | no |

There is no queue. To send later, use the job system that you have, such as Celery:

```python
@app.task(bind=True, max_retries=5)
def send_mail(self, message):
    try:
        mailculvert.send(**message, idempotency_key=self.request.id)
    except MailculvertError as error:
        if error.retry_at is None:
            raise
        raise self.retry(eta=error.retry_at)
```

An exception that a signal handler raises, such as Ctrl+C or a time limit of Celery, passes through `send`. If it came while an account had the message, the message counts as sent and its idempotency key as `unknown`. If it came earlier, for example while connecting, the key is free again.

## What is not here

A queue and scheduled retries, templates, bounces and webhooks, OAuth (so no personal Outlook and no Microsoft 365), connection pooling, a dashboard. If you need these, use the Mailculvert gateway, a server of its own.

## License

[Apache-2.0](LICENSE)

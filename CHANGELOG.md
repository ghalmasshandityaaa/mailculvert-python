# Changelog

Follows [Keep a Changelog](https://keepachangelog.com) and [Semantic Versioning](https://semver.org).

## 0.1.0 (unreleased)

The first version.

- Sends email through Gmail, Resend, Brevo, Mailjet, SMTP2GO, MailerSend, Postmark, Mailgun, SendGrid and any SMTP server
- Counts what each account has sent, also across threads, processes and restarts, and never goes over its limits
- Goes on with the next account when one fails, and never sends again when it is unclear whether a message was taken
- Idempotency keys
- Keeps its state in files, SQLite, PostgreSQL, MySQL or a store of your own
- `asend`, `ausage` and `averify` for asyncio

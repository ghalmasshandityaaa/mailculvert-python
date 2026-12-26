"""One application of ``test_processes.py``. Prints what became of each message."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor

from databases import Place, opened
from support import MESSAGE, brevo

from mailculvert import Mailculvert, MailculvertError


def main() -> None:
    work = json.loads(sys.argv[1])
    message = {**MESSAGE, **({"idempotency_key": work["key"]} if work["key"] else {})}
    with opened(Place(**work["place"])) as store:
        account = brevo(work["url"], limits=[{"max": work["max"], "per": "24h"}])
        mailculvert = Mailculvert([account], store=store, timeout=work["timeout"])

        def send(_: int) -> str:
            try:
                mailculvert.send(**message)
            except MailculvertError as error:
                print(error.code, error, file=sys.stderr)
                return error.code
            return "accepted"

        with ThreadPoolExecutor(10) as threads:
            print(json.dumps(list(threads.map(send, range(work["messages"])))))


main()

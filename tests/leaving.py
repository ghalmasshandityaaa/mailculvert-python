"""An application of ``test_processes.py`` whose interpreter ends while a message is on its way."""

from __future__ import annotations

import atexit
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from support import MESSAGE, brevo

from mailculvert import FileStore, Mailculvert


def main() -> None:
    how, url, directory = sys.argv[1:]
    mailculvert = Mailculvert([brevo(url)], store=FileStore(directory))
    send = partial(mailculvert.send, **MESSAGE, idempotency_key="k")
    match how:
        case "main":
            send()
        case "thread":
            threading.Thread(target=send).start()
        case "pool":
            ThreadPoolExecutor(1).submit(send)
        case "atexit":
            atexit.register(send)


main()

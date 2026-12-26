"""Interrupts a call at every moment at which a signal handler can, for ``test_processes.py``.

After each one, another thread must still get its turn, and new threads must still start. Hangs if they do not.
"""

from __future__ import annotations

import sys
import threading
from itertools import count
from types import FrameType

from support import brevo

from mailculvert import Mailculvert, MemoryStore


class GaveUp(BaseException):
    pass


def interrupt_at(moment: int) -> None:
    """Python runs signal handlers after a call of C code and at the begin of a function."""
    moments = count()

    def profile(frame: FrameType, event: str, _: object) -> None:
        if event in ("c_return", "call") and next(moments) == moment:
            raise GaveUp

    sys.setprofile(profile)


def main() -> None:
    mailculvert = Mailculvert([brevo("http://127.0.0.1:1")], store=MemoryStore(), timeout=2)
    for moment in count():
        try:
            interrupt_at(moment)
            mailculvert.usage()
        except GaveUp:
            pass
        else:
            sys.setprofile(None)
            print(moment)
            return
        finally:
            sys.setprofile(None)
        found: list[object] = []
        thread = threading.Thread(target=lambda found=found: found.append(mailculvert.usage()))
        thread.start()
        thread.join()
        assert found, f"interrupted at {moment}"


main()

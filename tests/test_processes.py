"""Several real processes on one store."""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import pytest
from databases import KINDS, Kind, Place, is_missing, new_place, opened
from support import BREVO_OK, MESSAGE, Do, Seen, Servers, brevo

from mailculvert import FileStore, Mailculvert

WORKER = Path(__file__).with_name("worker.py")
INTERRUPTED = Path(__file__).with_name("interrupted.py")
LEAVING = Path(__file__).with_name("leaving.py")


@pytest.fixture(params=KINDS)
def place(request: pytest.FixtureRequest, tmp_path: Path) -> Place:
    kind: Kind = request.param
    if missing := is_missing(kind):
        pytest.skip(missing)
    return new_place(kind, tmp_path)


def start(
    place: Place, url: str, *, messages: int = 1, limit: int, timeout: float = 60, key: str = ""
) -> subprocess.Popen[str]:
    work = {
        "place": asdict(place),
        "url": url,
        "messages": messages,
        "max": limit,
        "timeout": timeout,
        "key": key,
    }
    return subprocess.Popen([sys.executable, str(WORKER), json.dumps(work)], stdout=subprocess.PIPE, text=True)


def outcomes(child: subprocess.Popen[str]) -> list[str]:
    output, _ = child.communicate()
    found: list[str] = json.loads(output)
    return found


def used_in(place: Place) -> int:
    with opened(place) as store:
        return Mailculvert([brevo("http://127.0.0.1:1")], store=store).usage()[0].limits[0].used


def test_many_processes_at_once_never_exceed_a_limit(place: Place, servers: Servers) -> None:
    server = servers.vendor(BREVO_OK)
    children = [start(place, server.url, messages=10, limit=37) for _ in range(8)]
    found = [one for child in children for one in outcomes(child)]
    assert (found.count("accepted"), found.count("quota_exhausted")) == (37, 43), found
    assert len(server.requests) == 37
    assert used_in(place) == 37


def test_a_message_counts_although_its_process_is_killed_in_the_middle(place: Place, servers: Servers) -> None:
    arrived = threading.Event()

    def hang(_: Seen, __: int) -> Do:
        arrived.set()
        return "hang"

    child = start(place, servers.vendor(hang).url, limit=1, key="order-1")
    assert arrived.wait(30)
    child.kill()
    child.communicate()
    assert used_in(place) == 1

    others = servers.vendor(BREVO_OK)
    assert outcomes(start(place, others.url, limit=1)) == ["quota_exhausted"]
    assert outcomes(start(place, others.url, limit=1, key="order-1")) == ["in_progress"], "nobody knows that it is dead"
    time.sleep(1)
    dead = outcomes(start(place, others.url, limit=1, key="order-1", timeout=0.5))
    assert dead == ["unknown"], "it has been silent for twice the timeout"
    assert outcomes(start(place, others.url, limit=1, key="order-1")) == ["unknown"], "and it stays so"
    assert not others.requests


def test_processes_that_are_killed_at_any_moment_leave_a_count_that_is_never_too_small(
    place: Place, servers: Servers
) -> None:
    server = servers.vendor(BREVO_OK)
    for _ in range(3):
        before = len(server.requests)
        children = [start(place, server.url, messages=200, limit=1_000_000) for _ in range(5)]
        while len(server.requests) < before + 10:
            time.sleep(0.005)
        for child in children:
            time.sleep(random.uniform(0, 0.02))
            child.kill()
        for child in children:
            child.communicate()
    sent, used = len(server.requests), used_in(place)
    assert used >= sent
    assert outcomes(start(place, server.url, limit=1_000_000)) == ["accepted"]
    assert used_in(place) == used + 1, "the next process goes on"


def test_the_count_is_there_after_a_restart(servers: Servers, tmp_path: Path) -> None:
    server = servers.vendor(BREVO_OK)
    for count in (1, 2, 3):
        Mailculvert([brevo(server.url)], store=FileStore(tmp_path)).send(**MESSAGE)
        assert used_in(Place("file", str(tmp_path / ".."))) == 0
        assert Mailculvert([brevo(server.url)], store=FileStore(tmp_path)).usage()[0].limits[0].used == count


def test_an_interruption_at_any_moment_stops_neither_the_account_nor_new_threads() -> None:
    done = subprocess.run([sys.executable, str(INTERRUPTED)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert int(done.stdout) > 20


@pytest.mark.parametrize("how", ["main", "thread", "pool", "atexit"])
def test_an_interpreter_that_ends_waits_for_the_message_on_its_way(how: str, servers: Servers, tmp_path: Path) -> None:
    def slow(_: Seen, __: int) -> Do:
        time.sleep(0.5)
        return BREVO_OK

    server = servers.vendor(slow)
    command = [sys.executable, str(LEAVING), how, server.url, str(tmp_path / "state")]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, "")
    mailculvert = Mailculvert([brevo(server.url)], store=FileStore(tmp_path / "state"))
    assert mailculvert.send(**MESSAGE, idempotency_key="k").duplicate, "the outcome was recorded"
    assert mailculvert.usage()[0].limits[0].used == 1
    assert len(server.requests) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="this system does not fork")
@pytest.mark.parametrize("kind", ["file", "sqlite"])
def test_a_client_works_in_a_process_that_was_forked_while_another_thread_used_it(
    kind: Kind, servers: Servers, tmp_path: Path
) -> None:
    server = servers.vendor(BREVO_OK)
    with opened(Place(kind, str(tmp_path))) as store:
        mailculvert = Mailculvert([brevo(server.url)], store=store, timeout=10)
        mailculvert.send(**MESSAGE)
        with ThreadPoolExecutor(1) as other, warnings.catch_warnings():
            locks = list(mailculvert._locks.values())
            for lock in locks:
                other.submit(lock.acquire).result()
            # Python warns about forks with threads, which is what this is about.
            warnings.simplefilter("ignore", DeprecationWarning)
            child = os.fork()
            if child == 0:
                code = 1
                try:
                    mailculvert.send(**MESSAGE)
                    code = 0
                finally:
                    os._exit(code)
            status = os.waitpid(child, 0)[1]
            for lock in locks:
                other.submit(lock.release).result()
        assert os.waitstatus_to_exitcode(status) == 0
        assert mailculvert.usage()[0].limits[0].used == 2

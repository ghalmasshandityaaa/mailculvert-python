from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest
from databases import KINDS, POSTGRES_URL, Kind, is_missing, new_place, opened
from support import BREVO_OK, MESSAGE, Servers, brevo

from mailculvert import FileStore, Mailculvert, MailculvertError, MemoryStore, MySQLStore, PostgresStore, SQLiteStore
from mailculvert import Store as StoreType


@pytest.fixture(params=["memory", *KINDS])
def stores(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[list[StoreType]]:
    """The same place, opened several times."""
    if request.param == "memory":
        yield [MemoryStore()]
        return
    kind: Kind = request.param
    if missing := is_missing(kind):
        pytest.skip(missing)
    place = new_place(kind, tmp_path)
    with ExitStack() as stack:
        yield [stack.enter_context(opened(place)) for _ in range(5)]


def test_what_every_store_promises(stores: list[StoreType]) -> None:
    with ThreadPoolExecutor(20) as threads:
        # All at once, because two processes can create the table at the same time.
        assert list(threads.map(lambda store: store.load("a"), stores)) == [None] * len(stores)

        def race(value: str, version: int) -> None:
            saves = [threads.submit(stores[i % len(stores)].save, "a", f"{value}{i}", version) for i in range(20)]
            results = [one.result() for one in saves]
            assert results.count(True) == 1
            assert results.count(False) == 19
            for store in stores:
                assert store.load("a") == (f"{value}{results.index(True)}", version + 1)

        race("first", 0)
        race("second", 1)

    store = stores[0]
    for version in (0, 1, 3, 99):
        assert store.save("a", "x", version) is False
    assert store.save("b", "x", 1) is False, "there is nothing to replace"
    assert store.load("b") is None

    assert store.save("A", "another key", 0)
    found = store.load("a")
    assert found
    assert found[1] == 2
    large = '{"é🎉\\u0000\'\\"\\\\%s": "' + "x" * 300_000 + '"}'
    long_key = "account/" + "n" * 200
    assert store.save(long_key, large, 0)
    assert store.load(long_key) == (large, 1)
    for version in range(2, 30):
        assert store.save("a", str(version), version)
    assert store.load("a") == ("29", 30)


# Files ---------------------------------------------------------------------------------


def documents(root: Path) -> list[Path]:
    return sorted(root.glob("*.json"))


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such modes")
def test_only_the_owner_reads_the_files_git_does_not_see_them_and_old_ones_go_away(tmp_path: Path) -> None:
    root = tmp_path / "a" / "b"
    root.mkdir(parents=True)
    name = f"{'0' * 64}.12345678-1234-1234-1234-1234567890a"
    stale, fresh = root / f"{name}b.tmp", root / f"{name}c.tmp"
    stale.touch()
    fresh.touch()
    os.utime(stale, (0, 0))
    store = FileStore(root)
    for version in range(40):
        assert store.save("key", "1", version)
    assert len(documents(root)) == 32
    assert {mode(path) for path in documents(root)} == {0o600}
    assert (root / ".gitignore").read_text() == "*\n"
    assert list(root.glob("*.tmp")) == [fresh]
    made = tmp_path / "made"
    FileStore(made).load("key")
    assert mode(made) == 0o700


def test_the_files_of_others_in_the_directory_stay_as_they_are(tmp_path: Path) -> None:
    others = [tmp_path / "work.tmp", tmp_path / f"{'0' * 64}.tmp", tmp_path / "main.py"]
    for path in others:
        path.touch()
        os.utime(path, (0, 0))
    assert FileStore(tmp_path).save("key", "1", 0)
    assert sorted(tmp_path.iterdir()) == sorted([*others, *documents(tmp_path)]), "and there is no .gitignore"


@pytest.mark.parametrize("first", [1, 2], ids=["its number is free again", "others build on its version"])
def test_a_process_that_stands_still_for_many_versions_does_not_claim_to_know(
    first: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow, fast = FileStore(tmp_path), FileStore(tmp_path)
    assert slow.save("key", "first", 0)
    link = os.link

    def late(source: Any, target: Any) -> None:
        monkeypatch.setattr(os, "link", link)
        if first == 2:
            link(source, target)
        for version in range(first, 40):
            assert fast.save("key", f"fast{version}", version)
        if first == 1:
            link(source, target)

    monkeypatch.setattr(os, "link", late)
    with pytest.raises(OSError, match="nobody knows whether this change counted"):
        slow.save("key", "slow", 1)
    assert slow.load("key") == ("fast39", 40)
    assert slow.save("key", "next", 40)
    assert len(documents(tmp_path)) == 32, "the old number is gone"


def test_a_process_that_writes_slowly_knows_that_others_were_faster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow, fast = FileStore(tmp_path), FileStore(tmp_path)
    assert slow.save("key", "first", 0)
    fsync = os.fsync

    def late(file: int) -> None:
        monkeypatch.setattr(os, "fsync", fsync)
        for version in range(1, 40):
            assert fast.save("key", f"fast{version}", version)
        fsync(file)

    monkeypatch.setattr(os, "fsync", late)
    assert slow.save("key", "slow", 1) is False, "although the number 2 is free again"
    assert slow.load("key") == ("fast39", 40)
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("is_made", [False, True], ids=["not linked", "linked all the same"])
def test_a_file_that_windows_holds_for_a_moment_is_no_error(
    is_made: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    store = FileStore(tmp_path)
    assert store.save("key", "first", 0)
    link, read_text = os.link, Path.read_text

    def held_link(source: Any, target: Any) -> None:
        monkeypatch.setattr(os, "link", link)
        if is_made:
            link(source, target)
        raise PermissionError(13, "Access is denied")

    def held_read(path: Path, *more: Any) -> str:
        monkeypatch.setattr(Path, "read_text", read_text)
        raise PermissionError(13, "Access is denied")

    def held_unlink(*_: Any, **__: Any) -> None:
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(os, "link", held_link)
    monkeypatch.setattr(Path, "read_text", held_read)
    monkeypatch.setattr(Path, "unlink", held_unlink)
    assert store.save("key", "second", 1) is True, "also when the temporary file cannot be removed"
    assert store.load("key") == ("second", 2)
    assert len(documents(tmp_path)) == 2


def test_a_permission_that_is_missing_on_windows_is_an_error_with_advice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(*_: Any) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "link", denied)
    with pytest.raises(OSError, match=r"choose another directory with FileStore.*Access is denied"):
        FileStore(tmp_path).save("key", "x", 0)
    assert not list(tmp_path.glob("*.tmp"))


def test_a_directory_that_cannot_be_used_sends_nothing_and_says_what_to_do(servers: Servers, tmp_path: Path) -> None:
    server = servers.vendor(BREVO_OK)
    (tmp_path / "file").touch()
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    # Windows has no such modes, and nothing is locked for root.
    is_locked = sys.platform != "win32" and os.geteuid() != 0
    for root in (tmp_path / "file" / "x", *((locked, locked / "x") if is_locked else ())):
        with pytest.raises(
            MailculvertError, match=r"choose another directory with FileStore\(\.\.\.\), or a"
        ) as caught:
            Mailculvert([brevo(server.url)], store=FileStore(root)).send(**MESSAGE)
        assert caught.value.code == "store"
    assert not server.requests


def test_a_damaged_file_is_an_error_that_does_not_repeat_its_content(tmp_path: Path) -> None:
    store = FileStore(tmp_path)
    store.save("key", "x", 0)
    [path] = documents(tmp_path)
    for text in (
        "",
        "canary",
        '{"key":"other","version":1,"value":"canary"}',
        '{"key":"key","version":2,"value":"canary"}',
    ):
        path.write_text(text)
        with pytest.raises(OSError, match="damaged") as caught:
            store.load("key")
        assert "canary" not in str(caught.value)


# Databases -----------------------------------------------------------------------------


def test_the_name_of_a_table_cannot_hold_sql(tmp_path: Path) -> None:
    for make in (
        lambda: PostgresStore(lambda: None, table='a"; DROP'),  # type: ignore[arg-type, return-value]
        lambda: MySQLStore(lambda: None, table="a`b"),  # type: ignore[arg-type, return-value]
        lambda: SQLiteStore(tmp_path / "x.db", table="1a"),
        lambda: SQLiteStore(tmp_path / "x.db", table="a\n"),
        lambda: SQLiteStore(tmp_path / "x.db", table="a" * 64),
    ):
        with pytest.raises(MailculvertError, match="table") as caught:
            make()
        assert caught.value.code == "invalid_config"


def test_a_store_that_would_not_work_is_refused_at_once() -> None:
    connection: Any = object()
    with pytest.raises(MailculvertError, match="threads cannot share one connection"):
        PostgresStore(connection)
    with pytest.raises(MailculvertError, match="MemoryStore"):
        SQLiteStore(":memory:")


@pytest.mark.skipif(not POSTGRES_URL, reason="POSTGRES_URL is not set")
def test_nothing_is_prepared_on_a_connection_of_postgres_which_a_pooler_may_change(tmp_path: Path) -> None:
    from psycopg_pool import ConnectionPool

    with ConnectionPool(POSTGRES_URL, min_size=1, max_size=1) as pool:
        store = PostgresStore(pool, table=new_place("psycopg-pool", tmp_path).at)
        for version in range(20):
            assert store.save("a", str(version), version)
            assert store.load("a") == (str(version), version + 1)
        with pool.connection() as connection:
            assert connection.execute("SELECT count(*) FROM pg_prepared_statements").fetchone() == (0,)


@pytest.mark.skipif(not POSTGRES_URL, reason="POSTGRES_URL is not set")
def test_an_error_of_a_real_driver_shows_no_recipients(servers: Servers, tmp_path: Path) -> None:
    import psycopg

    place = new_place("psycopg", tmp_path)
    with opened(place) as store:
        store.load("a")
        with psycopg.connect(POSTGRES_URL) as connection:
            connection.execute(f"ALTER TABLE {place.at} ADD CHECK (value NOT LIKE '%example.net%')")
        server = servers.vendor(BREVO_OK)
        events: list[object] = []
        mailculvert = Mailculvert([brevo(server.url)], store=store, on_event=events.append)
        mailculvert.send(**MESSAGE, idempotency_key="k")
    assert "store_error" in repr(events)
    assert "violates check constraint" in repr(events)
    assert "example.net" not in repr(events)

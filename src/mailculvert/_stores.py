from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from pathlib import Path
from typing import Any, Protocol, TypeAlias, TypeVar

from ._errors import MailculvertError

T = TypeVar("T")


class Store(Protocol):
    """Keeps small JSON documents. A store of your own needs these two methods and nothing else.

    They are called from several threads, and an exception means that the state cannot be read or written.
    """

    def load(self, key: str) -> tuple[str, int] | None:
        """Value and version; ``None`` when there is no document with this key."""

    def save(self, key: str, value: str, expected_version: int) -> bool:
        """Writes version ``expected_version + 1`` if that is the stored version; 0 means that there must be none.

        ``False`` when somebody else was faster. It has to be one atomic step for all processes that use the store,
        and the document has to be durable when it returns ``True``.
        """
        ...


class MemoryStore:
    """For tests: every restart forgets what was sent, and each process counts alone."""

    def __init__(self) -> None:
        self._documents: dict[str, tuple[str, int]] = {}
        self._lock = threading.Lock()

    def load(self, key: str) -> tuple[str, int] | None:
        return self._documents.get(key)

    def save(self, key: str, value: str, expected_version: int) -> bool:
        with self._lock:
            _, version = self._documents.get(key, ("", 0))
            if version != expected_version:
                return False
            self._documents[key] = (value, version + 1)
            return True


# Files ---------------------------------------------------------------------------------

# How many versions of a document stay on the disk. Others can save more than a few while a process stands still for a
# moment, above all on Windows.
_KEPT = 32
_LEFT_OVER = 3600
# How long Windows may refuse a file before that is an error.
_PATIENCE = 1.0
_OUR_FILE = re.compile(r"[0-9a-f]{64}\.(?:[0-9]+\.json|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.tmp)")


class FileStore:
    """Files in a directory, for all processes of one machine.

    There is no lock. Each version of a document is a file of its own, ``<sha256 of the key>.<version>.json``, and the
    highest version is the current one. A hard link creates it complete and fails if it exists, so of all writers of a
    version exactly one wins, and one that is killed at any moment leaves the old version or the new one.

    That works on local disks only, not on network disks (NFS, SMB) and folders that a program synchronises.
    """

    def __init__(self, directory: str | os.PathLike[str] = ".mailculvert") -> None:
        # The application may change its working directory later.
        self._root = Path(directory).absolute()
        self._is_open = False

    def __repr__(self) -> str:
        return f"FileStore({str(self._root)!r})"

    def load(self, key: str) -> tuple[str, int] | None:
        with self._explained():
            return _patiently(lambda: self._load(key))

    def save(self, key: str, value: str, expected_version: int) -> bool:
        with self._explained():
            name, version = _name_of(key), expected_version + 1
            if max(self._versions(name), default=0) != expected_version:
                return False
            temporary = self._root / f"{name}.{uuid.uuid4()}.tmp"
            text = json.dumps({"key": key, "version": version, "value": value})
            try:
                _patiently(lambda: _write(temporary, text))
                if not _patiently(lambda: self._link(temporary, name, version)):
                    return False
                versions = self._versions(name)
            finally:
                # It may have been saved, so this may not fail. What stays is removed as a left-over.
                with suppress(OSError):
                    _patiently(lambda: temporary.unlink(missing_ok=True))
            _sync_directory(self._root)
            # This process stood still while others went on. Either they built on this version, or its number was free
            # again and nobody will read it. Nothing here tells which, and `False` could count a change twice.
            if (ahead := versions[0] - version) >= _KEPT:
                raise OSError(f"others saved {ahead} versions meanwhile: nobody knows whether this change counted")
            for old in versions:
                if old <= version - _KEPT:
                    # It has been saved, so nothing here may fail. Windows keeps a file that somebody reads.
                    with suppress(OSError):
                        self._path(name, old).unlink()
            return True

    def _load(self, key: str) -> tuple[str, int] | None:
        name = _name_of(key)
        while versions := self._versions(name):
            try:
                text = self._path(name, versions[0]).read_text("utf-8")
            except FileNotFoundError:
                continue  # Several newer versions came between the two steps.
            return _value_of(text, key, versions[0]), versions[0]
        return None

    def _link(self, temporary: Path, name: str, version: int) -> bool:
        # Asked again right before the link: writing the file can take so long that others are many versions ahead,
        # and then the number is free again.
        if max(self._versions(name), default=0) != version - 1:
            # A link that was refused can have been made all the same.
            return temporary.stat().st_nlink > 1
        try:
            os.link(temporary, self._path(name, version))
        except FileExistsError:
            return False
        return True

    @contextmanager
    def _explained(self) -> Iterator[None]:
        try:
            self._open()
            yield
        except (OSError, ValueError) as error:
            # The advice comes before the reason, because a long text is cut.
            raise OSError(
                f"cannot keep the state in {self._root}: choose another directory with FileStore(...), or a database "
                f"({error})"
            ) from error

    def _open(self) -> None:
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self._is_open:
            return
        files = os.listdir(self._root)
        # In a directory of somebody else it would hide the other files from git.
        if all(map(_OUR_FILE.fullmatch, files)):
            with suppress(FileExistsError):
                _write(self._root / ".gitignore", "*\n")
        for file in files:
            if file.endswith(".tmp") and _OUR_FILE.fullmatch(file):
                # Of a process that was killed. Another one may be removing it as well, or hold it on Windows.
                with suppress(OSError):
                    if time.time() - (self._root / file).stat().st_mtime > _LEFT_OVER:
                        (self._root / file).unlink()
        self._is_open = True

    def _versions(self, name: str) -> list[int]:
        """Highest first."""
        pattern = re.compile(rf"{name}\.([0-9]+)\.json")
        found = map(pattern.fullmatch, os.listdir(self._root))
        return sorted((int(match[1]) for match in found if match), reverse=True)

    def _path(self, name: str, version: int) -> Path:
        return self._root / f"{name}.{version}.json"


def _name_of(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _value_of(text: str, key: str, version: int) -> str:
    """Its error does not repeat the content."""
    with suppress(ValueError):
        match json.loads(text):
            case {"key": found, "version": number, "value": str(value)} if (found, number) == (key, version):
                return value
    raise OSError("a file is damaged")


def _patiently(step: Callable[[], T]) -> T:
    """Repeats a step that Windows refuses.

    It denies access to a file, or to its name, for as long as another process is deleting or reading it, and virus
    scanners read every new file. That looks like a missing permission, which is only one if it stays.
    """
    until = time.monotonic() + _PATIENCE
    while True:
        try:
            return step()
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= until:
                raise
        time.sleep(0.01)


def _write(path: Path, text: str) -> None:
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())


def _sync_directory(path: Path) -> None:
    """Makes a new name durable. Windows cannot open a directory."""
    if sys.platform == "win32":
        return
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    except OSError as error:
        if error.errno != errno.EINVAL:
            raise
    finally:
        os.close(directory)


# Databases -----------------------------------------------------------------------------


class Connection(Protocol):
    """What is used of a connection of the DB-API (PEP 249)."""

    def cursor(self) -> Any: ...
    def commit(self) -> object: ...
    def close(self) -> object: ...


class Pool(Protocol):
    """What is used of a ``ConnectionPool`` of ``psycopg_pool``."""

    def connection(self) -> AbstractContextManager[Connection]: ...


Connect: TypeAlias = Callable[[], Connection | AbstractContextManager[Connection]]


class _SqlStore:
    """Every operation is a transaction of its own: it asks for a connection, commits, and closes it.

    So it works from every thread. The connection must be a new one, or an unused one of a pool: one that the
    application is using would be committed and closed in the middle of its transaction.

    A function that opens a new connection works after a fork as well. A pool from before a fork does not: the
    processes would share its connections. Open it in each process, or call ``engine.dispose(close=False)`` of
    SQLAlchemy there first.
    """

    # Of the DB-API. SQLite has another one.
    _mark = "%s"
    _quote = '"'
    _columns = "id VARCHAR(255) PRIMARY KEY, version BIGINT NOT NULL, value TEXT NOT NULL"
    _insert = "INSERT INTO {table} (id, version, value) VALUES ({mark}, 1, {mark}) ON CONFLICT DO NOTHING"

    _update = "UPDATE {table} SET version = version + 1, value = {mark} WHERE id = {mark} AND version = {mark}"

    def __init__(self, connect: Connect | Pool, *, table: str = "mailculvert_state") -> None:
        if not isinstance(table, str) or not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,62}", table):
            raise MailculvertError(
                "invalid_config", '"table" is not a letter or _ followed by at most 62 letters, digits or _'
            )
        source = getattr(connect, "connection", connect)
        if not callable(source):
            raise MailculvertError(
                "invalid_config",
                f"{type(self).__name__} needs a pool or a function that opens a connection, "
                "because threads cannot share one connection",
            )
        self._connect: Callable[[], Any] = source
        self._is_ready = False
        # The name has been checked, and all values are parameters.
        names = {"table": f"{self._quote}{table}{self._quote}", "mark": self._mark}
        self._create_sql = f"CREATE TABLE IF NOT EXISTS {names['table']} ({self._columns})"
        self._select_sql = "SELECT value, version FROM {table} WHERE id = {mark}".format(**names)  # noqa: S608
        self._insert_sql = self._insert.format(**names)
        self._update_sql = self._update.format(**names)

    def load(self, key: str) -> tuple[str, int] | None:
        self._open()
        return self._find(key)

    def save(self, key: str, value: str, expected_version: int) -> bool:
        self._open()
        try:
            if expected_version == 0:
                return self._change(self._insert_sql, (key, value)) == 1
            return self._change(self._update_sql, (value, key, expected_version)) == 1
        except Exception as error:
            # PostgreSQL says so when its default is a stricter isolation, and has taken the change back.
            if "40001" in (getattr(error, "sqlstate", None), getattr(error, "pgcode", None)):
                return False
            raise

    def _open(self) -> None:
        if self._is_ready:
            return
        # An application whose user may not create tables can create it beforehand.
        if not self._exists():
            try:
                self._change(self._create_sql, ())
            except Exception:
                # Two processes can create it at once, and one of them gets an error although the table is there.
                if not self._exists():
                    raise
        self._is_ready = True

    def _exists(self) -> bool:
        try:
            self._find("")
        except Exception:
            return False
        return True

    def _find(self, key: str) -> tuple[str, int] | None:
        row = self._run(self._select_sql, (key,), lambda cursor: cursor.fetchone())
        if row is None:
            return None
        # Some applications have their connections give dicts.
        value, version = (row["value"], row["version"]) if isinstance(row, dict) else row
        return value, int(version)

    def _change(self, sql: str, values: Sequence[object]) -> int:
        """How many rows it changed."""
        return int(self._run(sql, values, lambda cursor: cursor.rowcount))

    def _run(self, sql: str, values: Sequence[object], read: Callable[[Any], Any]) -> Any:
        opened: Any = self._connect()
        # Some pools give a connection for the time of a `with`. A connection that is closed without a commit takes
        # everything back.
        with closing(opened) if hasattr(opened, "cursor") else opened as connection:
            # Poolers such as PgBouncer give the next transaction another server, which does not know what psycopg
            # prepared by itself.
            options = {"prepare": False} if hasattr(connection, "prepare_threshold") else {}
            with closing(connection.cursor()) as cursor:
                cursor.execute(sql, values, **options)
                result = read(cursor)
            # Also after a query, or the next one on this connection could see the same old state.
            connection.commit()
        return result


class PostgresStore(_SqlStore):
    """A table in PostgreSQL, with ``psycopg`` or ``psycopg2``.

    ``connect`` is a ``ConnectionPool`` of ``psycopg_pool``, best with ``check=ConnectionPool.check_connection``, which
    replaces connections that the server has closed; or a function that opens a connection, which is closed
    after each operation, such as ``lambda: psycopg.connect(url)`` or ``engine.raw_connection`` of SQLAlchemy.

    In a server that forks, each process needs a pool or an engine of its own, opened after the fork.
    """


class MySQLStore(_SqlStore):
    """A table in MySQL or MariaDB, with ``pymysql`` or ``mysqlclient``.

    ``connect`` is a function that opens a connection, which is closed after each operation, such as
    ``lambda: pymysql.connect(...)`` or ``engine.raw_connection`` of SQLAlchemy.

    In a server that forks, each process needs an engine of its own, opened after the fork.
    """

    _quote = "`"
    # The usual collations take `a` and `A` for one key.
    _columns = (
        "id VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin PRIMARY KEY, version BIGINT NOT NULL, "
        "value LONGTEXT CHARACTER SET utf8mb4 NOT NULL"
    )
    _insert = "INSERT IGNORE INTO {table} (id, version, value) VALUES ({mark}, 1, {mark})"


class SQLiteStore(_SqlStore):
    """A table in a SQLite file, whose directory must exist.

    Best a file of its own. In one of the application, ``send`` fails with ``database is locked`` after 5 seconds if it
    is called inside of an open write transaction.
    """

    _mark = "?"

    def __init__(self, path: str | os.PathLike[str], *, table: str = "mailculvert_state") -> None:
        if os.fspath(path) in ("", ":memory:"):
            raise MailculvertError("invalid_config", "SQLiteStore needs a file: use MemoryStore() for tests")
        file = Path(path).absolute()
        # How long a statement waits for another process.
        super().__init__(lambda: sqlite3.connect(file, timeout=5), table=table)

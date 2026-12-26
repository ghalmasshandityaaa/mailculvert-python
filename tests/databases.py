"""The stores under test. PostgreSQL and MySQL run where these variables point; without them their tests are skipped."""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import psycopg
import psycopg2
import pymysql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pymysql.cursors import DictCursor

from mailculvert import FileStore, MySQLStore, PostgresStore, SQLiteStore, Store

POSTGRES_URL = os.environ.get("POSTGRES_URL", "")
MYSQL_URL = os.environ.get("MYSQL_URL", "")

Kind = Literal[
    "file", "sqlite", "psycopg-pool", "psycopg", "psycopg-serializable", "psycopg2", "pymysql", "pymysql-autocommit"
]
# Every kind of store that other processes can open.
KINDS: tuple[Kind, ...] = Kind.__args__  # type: ignore[attr-defined]


@dataclass(frozen=True)
class Place:
    """Where a store is, so that a child process can open the same one."""

    kind: Kind
    at: str


def is_missing(kind: Kind) -> str | None:
    if kind.startswith("psycopg") and not POSTGRES_URL:
        return "POSTGRES_URL is not set"
    if kind.startswith("pymysql") and not MYSQL_URL:
        return "MYSQL_URL is not set"
    return None


def new_place(kind: Kind, directory: Path) -> Place:
    return Place(kind, str(directory) if kind in ("file", "sqlite") else f"t_{secrets.token_hex(6)}")


def mysql(**more: Any) -> Any:
    url = urlsplit(MYSQL_URL)
    return pymysql.connect(
        host=url.hostname or "",
        port=url.port or 3306,
        user=url.username or "",
        password=url.password or "",
        database=url.path[1:],
        **more,
    )


@contextmanager
def opened(place: Place) -> Iterator[Store]:
    at = place.at
    match place.kind:
        case "file":
            yield FileStore(Path(at) / "state")
        case "sqlite":
            yield SQLiteStore(Path(at) / "state.db")
        case "psycopg-pool":
            with ConnectionPool(POSTGRES_URL, min_size=1, max_size=4) as pool:
                yield PostgresStore(pool, table=at)
        case "psycopg":
            yield PostgresStore(lambda: psycopg.connect(POSTGRES_URL, autocommit=True, row_factory=dict_row), table=at)
        case "psycopg-serializable":
            strict = "-c default_transaction_isolation=serializable"
            yield PostgresStore(lambda: psycopg.connect(POSTGRES_URL, options=strict), table=at)
        case "psycopg2":
            yield PostgresStore(lambda: psycopg2.connect(POSTGRES_URL), table=at)
        case "pymysql":
            yield MySQLStore(mysql, table=at)
        case "pymysql-autocommit":
            yield MySQLStore(lambda: mysql(autocommit=True, cursorclass=DictCursor), table=at)

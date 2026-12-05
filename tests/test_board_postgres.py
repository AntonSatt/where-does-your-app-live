"""The Postgres board against a real database.

Skipped unless TEST_DATABASE_URL is set. Runs in a throwaway schema that is
dropped afterwards, so it never touches existing tables. For a local run:

    docker run -d --rm --name wdyal-pg -p 127.0.0.1:55432:5432 \
        -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17-alpine
    TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres .venv/bin/pytest
"""

import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import asyncpg
import pytest

from app.board import Entry, PostgresBoard

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL is not set")


def at(minutes_ago):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


def test_postgres_board_round_trip():
    schema = f"test_board_{secrets.token_hex(4)}"

    async def run():
        admin = await asyncpg.connect(DSN)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        try:
            board = await PostgresBoard.connect(DSN, search_path=schema)
            try:
                # Connecting twice must be harmless: the schema statements are idempotent.
                again = await PostgresBoard.connect(DSN, search_path=schema)
                await again.close()

                await board.record(Entry("a.com", "european", "Hetzner", "DE", at(30)))
                await board.record(Entry("b.com", "us_owned", "Amazon Web Services", "US", at(20)))
                await board.record(Entry("a.com", "us_front_door", "Cloudflare", "US", at(10)))
                await board.record(Entry("old.com", "european", None, None, at(24 * 60)))
                entries = await board.recent(at(60), 10)
                stored = await admin.fetchval(f'SELECT count(*) FROM "{schema}".lookups')
            finally:
                await board.close()
        finally:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()
        return entries, stored

    entries, stored = asyncio.run(run())
    assert [(e.domain, e.verdict) for e in entries] == [("a.com", "us_front_door"), ("b.com", "us_owned")]
    assert entries[0].owner == "Cloudflare" and entries[0].at.tzinfo is not None
    assert stored == 4  # every lookup is kept; the board shows the latest per domain


def test_replicas_starting_together_and_pg_variables(monkeypatch):
    """Three replicas create the table at once, all through the PG* variables."""
    url = urlsplit(DSN)
    for name, value in {"PGHOST": url.hostname, "PGPORT": str(url.port or 5432), "PGUSER": url.username,
                        "PGPASSWORD": url.password, "PGDATABASE": url.path.lstrip("/")}.items():
        if value:
            monkeypatch.setenv(name, value)
    schema = f"test_board_{secrets.token_hex(4)}"

    async def run():
        admin = await asyncpg.connect(DSN)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        try:
            boards = await asyncio.gather(*(PostgresBoard.connect("", search_path=schema) for _ in range(3)))
            await boards[0].record(Entry("a.com", "european", "Hetzner", "DE", at(1)))
            seen = [len(await b.recent(at(60), 10)) for b in boards]
            for b in boards:
                await b.close()
        finally:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()
        return seen

    assert asyncio.run(run()) == [1, 1, 1]  # one shared table, every replica sees the lookup


def test_postgres_history_matches_the_memory_history():
    """The SQL and the Python version of the history must give one answer."""
    from app.board import MemoryBoard

    day = 24 * 60
    entries = [
        Entry("old.com", "european", None, None, at(40 * day)),
        Entry("a.com", "european", "Hetzner", "DE", at(2 * day)),
        Entry("a.com", "european", "Hetzner", "DE", at(day + 30)),
        Entry("b.com", "us_owned", "Amazon Web Services", "US", at(day + 20)),
        Entry("a.com", "us_front_door", "Cloudflare", "US", at(50)),
        Entry("c.com", "unknown", None, None, at(40)),
        Entry("c.com", "european", "UpCloud", "FI", at(30)),
        Entry("d.com", "european", None, None, at(25)),
        Entry("d.com", "us_owned", None, None, at(20)),
        Entry("d.com", "european", None, None, at(15)),
        Entry("b.com", "unknown", None, None, at(10)),
    ]
    schema = f"test_board_{secrets.token_hex(4)}"

    async def run():
        admin = await asyncpg.connect(DSN)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        memory = MemoryBoard()
        try:
            board = await PostgresBoard.connect(DSN, search_path=schema)
            try:
                for e in entries:
                    await board.record(e)
                    await memory.record(e)
                return await board.history(changes=1, per_day=2), await memory.history(changes=1, per_day=2)
            finally:
                await board.close()
        finally:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
            await admin.close()

    from_sql, from_python = asyncio.run(run())
    assert from_sql == from_python
    assert from_sql["lookups"] == 11 and from_sql["domains"] == 5 and from_sql["changed"] == 2
    assert [c["domain"] for c in from_sql["changes"]] == ["d.com"]
    # Lists capped at two per day, counts never capped (holds whichever side of midnight UTC this runs).
    assert all(len(d["entries"]) == min(d["domains"], 2) for d in from_sql["days"])

"""Tonight's board and its history: every domain checked, with its verdict.

With DATABASE_URL (or the standard PG* variables) set, the board lives in
Postgres and every replica shares it. Without them, the board lives in
memory: fine on a laptop, but each replica keeps its own list and a restart
empties it.

The board shows the latest verdict per domain from the last few hours. The
history keeps every lookup, so it can count domains per day and notice when
a domain's verdict changes, say when a company moves off AWS.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import asyncpg

log = logging.getLogger(__name__)

WINDOW_HOURS = float(os.environ.get("BOARD_WINDOW_HOURS", "12"))
SHOWN = 50
COUNTED = 500
HISTORY_DAYS = 14
CHANGES_SHOWN = 20
DAY_LISTED = 50  # domains listed per day; the count still covers all of them

SCHEMA = """
CREATE TABLE IF NOT EXISTS lookups (
    id            bigserial PRIMARY KEY,
    domain        text        NOT NULL,
    verdict       text        NOT NULL,
    owner         text,
    owner_country text,
    looked_up_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS lookups_looked_up_at_idx ON lookups (looked_up_at DESC);
CREATE INDEX IF NOT EXISTS lookups_domain_idx ON lookups (domain, looked_up_at);
"""

# Any fixed number works, as long as every replica takes the same one.
SCHEMA_LOCK = 774_201_124


async def apply_schema(conn: asyncpg.Connection) -> None:
    """Create the table and index. Replicas that start together take turns:
    CREATE ... IF NOT EXISTS alone still lets two of them collide."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", SCHEMA_LOCK)
        await conn.execute(SCHEMA)


def configured_dsn() -> str | None:
    """Where Postgres is, from the environment.

    DATABASE_URL wins. Without it, the standard PG* variables that a Helm
    chart or an operator secret often provides work too; the result is then
    "", and asyncpg reads them itself. None means no database: use memory.
    """
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if dsn:
        return dsn
    if os.environ.get("PGHOST", "").strip():
        return ""
    return None

VERDICT_ORDER = ["european", "us_front_door", "us_owned", "non_european", "unknown"]


@dataclass(frozen=True)
class Entry:
    domain: str
    verdict: str
    owner: str | None
    owner_country: str | None
    at: datetime

    def to_json(self) -> dict:
        return {
            "domain": self.domain,
            "verdict": self.verdict,
            "owner": self.owner,
            "owner_country": self.owner_country,
            "at": self.at.isoformat(),
        }


def entry_from_result(result: dict) -> Entry | None:
    """Only real, public domains go on the board. An IP address could be
    someone's home connection, and a name without servers says nothing."""
    domain = result.get("domain") or ""
    hosts = result.get("hosts") or []
    if not domain or not hosts:
        return None
    try:
        ipaddress.ip_address(domain)
        return None
    except ValueError:
        pass
    first = hosts[0]
    return Entry(
        domain=domain,
        verdict=result["verdict"]["code"],
        owner=first.get("owner"),
        owner_country=first.get("owner_country"),
        at=datetime.now(timezone.utc),
    )


def summarize(entries: list[Entry]) -> dict[str, int]:
    counts = {code: 0 for code in VERDICT_ORDER}
    for e in entries:
        counts[e.verdict] = counts.get(e.verdict, 0) + 1
    return {code: n for code, n in counts.items() if n}


def window_start() -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=WINDOW_HOURS)


def history_start(days: int, now: datetime | None = None) -> datetime:
    """Midnight UTC at the start of the oldest day the history shows."""
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    return datetime.combine(today - timedelta(days=days - 1), time.min, tzinfo=timezone.utc)


def _ordered(counts: dict[str, int]) -> dict[str, int]:
    known = {code: counts[code] for code in VERDICT_ORDER if counts.get(code)}
    return known | {code: n for code, n in counts.items() if code not in known and n}


def _listed(e: Entry) -> dict:
    return {"domain": e.domain, "verdict": e.verdict, "owner": e.owner, "owner_country": e.owner_country}


def _day_rows(counts: dict[date, dict[str, int]], listed: dict[date, list[dict]]) -> list[dict]:
    return [
        {"day": day.isoformat(), "domains": sum(c.values()), "counts": _ordered(c), "entries": listed.get(day, [])}
        for day, c in sorted(counts.items(), reverse=True)
    ]


def history_from_entries(
    entries: list[Entry], days: int, changes: int, per_day: int = DAY_LISTED, now: datetime | None = None
) -> dict:
    """The history from a list of lookups, oldest first. PostgresBoard.history
    computes the same thing in SQL; the tests hold the two to one answer.

    - days: per UTC day, the domains checked that day, each counted once with
      its last verdict of the day. Only days with lookups, newest first, and
      up to per_day of the domains listed, the most recently checked first.
    - changes: the latest change per domain, newest first. "unknown" is left
      out, since it usually means a lookup that half failed, not a move.
    """
    start = history_start(days, now)
    last_of_day: dict[date, dict[str, Entry]] = {}
    last: dict[str, str] = {}
    moves: dict[str, dict] = {}
    for e in sorted(entries, key=lambda e: e.at):
        if e.at >= start:
            last_of_day.setdefault(e.at.astimezone(timezone.utc).date(), {})[e.domain] = e
        if e.verdict == "unknown":
            continue
        before = last.get(e.domain)
        if before is not None and before != e.verdict:
            moves[e.domain] = {"domain": e.domain, "from": before, "to": e.verdict, "at": e.at}
        last[e.domain] = e.verdict
    counted = {day: _count(e.verdict for e in seen.values()) for day, seen in last_of_day.items()}
    # Newest first, by domain when two share a time (as ORDER BY looked_up_at DESC, domain).
    listed = {
        day: [_listed(e) for e in sorted(sorted(seen.values(), key=lambda e: e.domain), key=lambda e: e.at, reverse=True)][:per_day]
        for day, seen in last_of_day.items()
    }
    newest = sorted(moves.values(), key=lambda m: m["at"], reverse=True)
    return {
        "since": min((e.at for e in entries), default=None),
        "lookups": len(entries),
        "domains": len({e.domain for e in entries}),
        "changed": len(moves),
        "days": _day_rows(counted, listed),
        "changes": newest[:changes],
    }


def _count(verdicts) -> dict[str, int]:
    counts: dict[str, int] = {}
    for v in verdicts:
        counts[v] = counts.get(v, 0) + 1
    return counts


def history_to_json(h: dict) -> dict:
    return {
        **h,
        "since": h["since"].isoformat() if h["since"] else None,
        "changes": [{**c, "at": c["at"].isoformat()} for c in h["changes"]],
    }


class MemoryBoard:
    storage = "memory"

    def __init__(self, max_items: int = 5000, note: str | None = None) -> None:
        # Every lookup, oldest first. The oldest fall off once it is full.
        self._log: deque[Entry] = deque(maxlen=max_items)
        self.note = note

    async def record(self, entry: Entry) -> None:
        self._log.append(entry)

    async def recent(self, since: datetime, limit: int) -> list[Entry]:
        latest: dict[str, Entry] = {}
        for e in reversed(self._log):
            latest.setdefault(e.domain, e)
        newest_first = sorted((e for e in latest.values() if e.at >= since), key=lambda e: e.at, reverse=True)
        return newest_first[:limit]

    async def history(self, days: int = HISTORY_DAYS, changes: int = CHANGES_SHOWN, per_day: int = DAY_LISTED) -> dict:
        return history_from_entries(list(self._log), days, changes, per_day)

    def oldest_first(self) -> list[Entry]:
        return list(self._log)

    async def close(self) -> None:
        pass


class PostgresBoard:
    storage = "postgres"
    note = None

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str, search_path: str | None = None) -> PostgresBoard:
        """Connect and create the table. An empty dsn means the PG* variables."""
        settings = {"search_path": search_path} if search_path else None
        pool = await asyncpg.create_pool(dsn or None, min_size=1, max_size=5, command_timeout=5, server_settings=settings)
        try:
            async with pool.acquire() as conn:
                await apply_schema(conn)
        except BaseException:
            await pool.close()
            raise
        return cls(pool)

    async def record(self, entry: Entry) -> None:
        await self._pool.execute(
            "INSERT INTO lookups (domain, verdict, owner, owner_country, looked_up_at) VALUES ($1, $2, $3, $4, $5)",
            entry.domain,
            entry.verdict,
            entry.owner,
            entry.owner_country,
            entry.at,
        )

    async def recent(self, since: datetime, limit: int) -> list[Entry]:
        # Every lookup is kept; the board shows the latest one per domain.
        rows = await self._pool.fetch(
            """
            SELECT domain, verdict, owner, owner_country, looked_up_at FROM (
                SELECT DISTINCT ON (domain) domain, verdict, owner, owner_country, looked_up_at
                FROM lookups
                WHERE looked_up_at >= $1
                ORDER BY domain, looked_up_at DESC
            ) latest
            ORDER BY looked_up_at DESC
            LIMIT $2
            """,
            since,
            limit,
        )
        return [Entry(r["domain"], r["verdict"], r["owner"], r["owner_country"], r["looked_up_at"]) for r in rows]

    async def history(self, days: int = HISTORY_DAYS, changes: int = CHANGES_SHOWN, per_day: int = DAY_LISTED) -> dict:
        """Same answer as history_from_entries, computed in the database."""
        async with self._pool.acquire() as conn:
            totals = await conn.fetchrow(
                "SELECT count(*) AS lookups, count(DISTINCT domain) AS domains, min(looked_up_at) AS since FROM lookups")
            day_rows = await conn.fetch(
                """
                SELECT day, verdict, count(*) AS n FROM (
                    SELECT DISTINCT ON (day, domain) day, domain, verdict FROM (
                        SELECT (looked_up_at AT TIME ZONE 'UTC')::date AS day, domain, verdict, looked_up_at, id
                        FROM lookups
                        WHERE looked_up_at >= $1
                    ) t
                    ORDER BY day, domain, looked_up_at DESC, id DESC
                ) last_of_day
                GROUP BY day, verdict
                """,
                history_start(days),
            )
            listed_rows = await conn.fetch(
                """
                SELECT day, domain, verdict, owner, owner_country FROM (
                    SELECT *, row_number() OVER (PARTITION BY day ORDER BY looked_up_at DESC, domain) AS rn
                    FROM (
                        SELECT DISTINCT ON (day, domain) day, domain, verdict, owner, owner_country, looked_up_at
                        FROM (
                            SELECT (looked_up_at AT TIME ZONE 'UTC')::date AS day,
                                   domain, verdict, owner, owner_country, looked_up_at, id
                            FROM lookups
                            WHERE looked_up_at >= $1
                        ) t
                        ORDER BY day, domain, looked_up_at DESC, id DESC
                    ) last_of_day
                ) ranked
                WHERE rn <= $2
                ORDER BY day, rn
                """,
                history_start(days),
                per_day,
            )
            move_rows = await conn.fetch(
                """
                WITH seq AS (
                    SELECT domain, verdict, looked_up_at,
                           lag(verdict) OVER (PARTITION BY domain ORDER BY looked_up_at, id) AS before
                    FROM lookups
                    WHERE verdict <> 'unknown'
                ), moves AS (
                    SELECT DISTINCT ON (domain) domain, before, verdict, looked_up_at
                    FROM seq
                    WHERE before IS NOT NULL AND before <> verdict
                    ORDER BY domain, looked_up_at DESC
                )
                SELECT domain, before, verdict, looked_up_at, count(*) OVER () AS total
                FROM moves
                ORDER BY looked_up_at DESC
                LIMIT $1
                """,
                changes,
            )
        counts: dict[date, dict[str, int]] = {}
        for r in day_rows:
            counts.setdefault(r["day"], {})[r["verdict"]] = r["n"]
        listed: dict[date, list[dict]] = {}
        for r in listed_rows:
            listed.setdefault(r["day"], []).append(
                {"domain": r["domain"], "verdict": r["verdict"], "owner": r["owner"], "owner_country": r["owner_country"]})
        return {
            "since": totals["since"],
            "lookups": totals["lookups"],
            "domains": totals["domains"],
            "changed": move_rows[0]["total"] if move_rows else 0,
            "days": _day_rows(counts, listed),
            "changes": [
                {"domain": r["domain"], "from": r["before"], "to": r["verdict"], "at": r["looked_up_at"]}
                for r in move_rows
            ],
        }

    async def close(self) -> None:
        await self._pool.close()


async def open_board(dsn: str | None = None, attempts: int = 5) -> MemoryBoard | PostgresBoard:
    dsn = dsn if dsn is not None else configured_dsn()
    if dsn is None:
        log.info("neither DATABASE_URL nor PGHOST is set, tonight's board lives in memory")
        return MemoryBoard()
    for attempt in range(1, attempts + 1):
        try:
            board = await PostgresBoard.connect(dsn)
            log.info("tonight's board lives in Postgres")
            return board
        except Exception as e:  # noqa: BLE001 - any failure here means "no database yet"
            log.warning("Postgres not reachable (attempt %d of %d): %s", attempt, attempts, type(e).__name__)
            if attempt < attempts:
                await asyncio.sleep(min(2 * attempt, 8))
    log.error("could not reach Postgres yet, tonight's board starts in memory")
    return MemoryBoard(note=WAITING_NOTE)


WAITING_NOTE = "Postgres isn't answering yet. Lookups are kept in memory and move over when it does."
RETRY_SECONDS = 10


async def connect_later(dsn: str, fallback: MemoryBoard, install, connect=None, delay: float = RETRY_SECONDS) -> None:
    """Keep trying Postgres in the background, for a database that starts
    after the app. Once it answers, copy over what the memory board holds and
    hand the new board to install()."""
    connect = connect or PostgresBoard.connect
    while True:
        await asyncio.sleep(delay)
        try:
            board = await connect(dsn)
        except Exception as e:  # noqa: BLE001 - still starting; try again
            log.info("Postgres still not reachable: %s", type(e).__name__)
            continue
        for entry in fallback.oldest_first():
            await board.record(entry)
        install(board)
        log.info("Postgres answered, tonight's board now lives there")
        return

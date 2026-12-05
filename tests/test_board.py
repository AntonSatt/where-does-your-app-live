"""Tonight's board: what goes on it, memory storage and the HTTP API."""

import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import main
from app.board import (
    Entry,
    MemoryBoard,
    configured_dsn,
    connect_later,
    entry_from_result,
    history_from_entries,
    history_to_json,
    summarize,
)


def test_connect_later_moves_the_board_once_postgres_answers():
    fallback = MemoryBoard()
    target = MemoryBoard()  # stands in for Postgres
    attempts = []
    installed = []

    async def connect(dsn):
        attempts.append(dsn)
        if len(attempts) < 3:
            raise ConnectionRefusedError
        return target

    async def run():
        await fallback.record(Entry("a.com", "european", "Hetzner", "DE", at(2)))
        await fallback.record(Entry("b.com", "us_owned", "Amazon Web Services", "US", at(1)))
        await connect_later("postgresql://db/app", fallback, installed.append, connect=connect, delay=0)
        return await target.recent(at(60), 10)

    entries = asyncio.run(run())
    assert len(attempts) == 3 and installed == [target]
    assert [e.domain for e in entries] == ["b.com", "a.com"]  # carried over, order kept


def test_configured_dsn(monkeypatch):
    for name in ("DATABASE_URL", "PGHOST"):
        monkeypatch.delenv(name, raising=False)
    assert configured_dsn() is None  # nothing set: memory
    monkeypatch.setenv("DATABASE_URL", " ")
    assert configured_dsn() is None
    monkeypatch.setenv("PGHOST", "db")
    assert configured_dsn() == ""  # asyncpg reads the PG* variables itself
    monkeypatch.setenv("DATABASE_URL", "postgresql://db/app")
    assert configured_dsn() == "postgresql://db/app"  # DATABASE_URL wins


def result(domain, code="european", hosts=None):
    if hosts is None:
        hosts = [{"owner": "Hetzner", "owner_country": "DE"}]
    return {"domain": domain, "verdict": {"code": code}, "hosts": hosts}


def at(minutes_ago):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


def test_entry_from_result_keeps_real_domains():
    e = entry_from_result(result("hetzner.com"))
    assert (e.domain, e.verdict, e.owner, e.owner_country) == ("hetzner.com", "european", "Hetzner", "DE")


def test_entry_from_result_skips_ips_and_empty_answers():
    # An IP address could be someone's home connection.
    assert entry_from_result(result("203.0.113.7")) is None
    assert entry_from_result(result("2001:db8::1")) is None
    assert entry_from_result(result("example.com", code="unknown", hosts=[])) is None


def test_memory_board_keeps_the_latest_per_domain_newest_first():
    board = MemoryBoard()

    async def run():
        await board.record(Entry("a.com", "european", "Hetzner", "DE", at(30)))
        await board.record(Entry("b.com", "us_owned", "Amazon Web Services", "US", at(20)))
        await board.record(Entry("a.com", "us_front_door", "Cloudflare", "US", at(10)))
        return await board.recent(at(60), 10)

    entries = asyncio.run(run())
    assert [(e.domain, e.verdict) for e in entries] == [("a.com", "us_front_door"), ("b.com", "us_owned")]


def test_memory_board_window_and_limit():
    board = MemoryBoard()

    async def run():
        await board.record(Entry("old.com", "european", None, None, at(24 * 60)))
        for i in range(5):
            await board.record(Entry(f"n{i}.com", "european", None, None, at(5 - i)))
        return await board.recent(at(60), 3)

    entries = asyncio.run(run())
    assert [e.domain for e in entries] == ["n4.com", "n3.com", "n2.com"]


def test_summarize_counts_in_a_fixed_order():
    entries = [Entry(f"{i}.com", code, None, None, at(1)) for i, code in enumerate(["us_owned", "european", "european"])]
    assert list(summarize(entries).items()) == [("european", 2), ("us_owned", 1)]


class FakeLookup:
    async def run(self, domain):
        return {**result(domain), "cached": False}


def test_api_records_lookups_on_the_board():
    main.app.state.board = MemoryBoard()
    main.app.state.lookup = FakeLookup()
    client = TestClient(main.app)  # no lifespan: no network, state set above

    assert client.get("/api/lookup", params={"domain": "hetzner.com"}).status_code == 200
    body = client.get("/api/board").json()
    assert body["storage"] == "memory"
    assert body["total"] == 1 and body["counts"] == {"european": 1}
    assert body["entries"][0]["domain"] == "hetzner.com"

    # board=false answers as usual but keeps the domain off the public board.
    assert client.get("/api/lookup", params={"domain": "intranet.example.com", "board": "false"}).status_code == 200
    assert [e["domain"] for e in client.get("/api/board").json()["entries"]] == ["hetzner.com"]


def utc(day, hour=12):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc)


HISTORY = [
    Entry("old.com", "european", None, None, datetime(2026, 11, 1, 12, tzinfo=timezone.utc)),
    Entry("a.com", "european", "Hetzner", "DE", utc(3, 10)),
    Entry("a.com", "european", "Hetzner", "DE", utc(4, 9)),
    Entry("b.com", "us_owned", "Amazon Web Services", "US", utc(4, 10)),
    Entry("a.com", "us_front_door", "Cloudflare", "US", utc(5, 8)),
    Entry("c.com", "unknown", None, None, utc(5, 9)),
    Entry("c.com", "european", "UpCloud", "FI", utc(5, 10)),
    Entry("a.com", "us_front_door", "Cloudflare", "US", utc(5, 11)),
    Entry("b.com", "unknown", None, None, utc(5, 11)),
]


def test_history_counts_each_domain_once_per_day_with_its_last_verdict():
    h = history_from_entries(HISTORY, days=14, changes=20, now=utc(5, 12))
    assert (h["lookups"], h["domains"], h["since"]) == (9, 4, HISTORY[0].at)
    assert [(d["day"], d["domains"], d["counts"]) for d in h["days"]] == [  # newest first, old.com is outside the 14 days
        ("2026-12-05", 3, {"european": 1, "us_front_door": 1, "unknown": 1}),
        ("2026-12-04", 2, {"european": 1, "us_owned": 1}),
        ("2026-12-03", 1, {"european": 1}),
    ]


def test_history_lists_each_days_domains_most_recent_first():
    h = history_from_entries(HISTORY, days=14, changes=20, now=utc(5, 12))
    # a.com and b.com were last checked at the same minute on the 5th: by name, then c.com.
    assert h["days"][0]["entries"] == [
        {"domain": "a.com", "verdict": "us_front_door", "owner": "Cloudflare", "owner_country": "US"},
        {"domain": "b.com", "verdict": "unknown", "owner": None, "owner_country": None},
        {"domain": "c.com", "verdict": "european", "owner": "UpCloud", "owner_country": "FI"},
    ]
    assert [e["domain"] for e in h["days"][1]["entries"]] == ["b.com", "a.com"]

    capped = history_from_entries(HISTORY, days=14, changes=20, per_day=2, now=utc(5, 12))
    assert capped["days"][0]["domains"] == 3  # the count covers every domain
    assert [e["domain"] for e in capped["days"][0]["entries"]] == ["a.com", "b.com"]


def test_history_changes_ignore_unknown_and_keep_the_latest_move():
    h = history_from_entries(HISTORY, days=14, changes=20, now=utc(5, 12))
    # c.com went unknown -> european and b.com us_owned -> unknown: neither is a move.
    assert h["changed"] == 1
    assert h["changes"] == [{"domain": "a.com", "from": "european", "to": "us_front_door", "at": utc(5, 8)}]

    flip = [Entry("d.com", "european", None, None, utc(1)), Entry("d.com", "us_owned", None, None, utc(2)),
            Entry("d.com", "european", None, None, utc(3)), Entry("e.com", "european", None, None, utc(1)),
            Entry("e.com", "non_european", None, None, utc(4))]
    h = history_from_entries(flip, days=14, changes=1, now=utc(5))
    assert h["changed"] == 2  # counted in full, listed up to the limit
    assert h["changes"] == [{"domain": "e.com", "from": "european", "to": "non_european", "at": utc(4)}]
    d_only = history_from_entries(flip[:3], days=14, changes=5, now=utc(5))
    assert [(c["from"], c["to"]) for c in d_only["changes"]] == [("us_owned", "european")]


def test_history_of_an_empty_board():
    h = history_from_entries([], days=14, changes=20)
    assert h == {"since": None, "lookups": 0, "domains": 0, "changed": 0, "days": [], "changes": []}
    assert history_to_json(h)["since"] is None


def test_memory_board_keeps_every_lookup_for_the_history():
    board = MemoryBoard(max_items=3)

    async def run():
        for i in range(4):
            await board.record(Entry("a.com", "european" if i % 2 else "us_owned", None, None, at(10 - i)))
        return await board.history(), await board.recent(at(60), 10)

    h, recent = asyncio.run(run())
    assert h["lookups"] == 3  # the oldest fell off
    assert [e.domain for e in recent] == ["a.com"]  # the board still shows one row per domain


def test_api_history_follows_new_lookups():
    main.app.state.board = MemoryBoard()
    main.app.state.lookup = FakeLookup()
    client = TestClient(main.app)

    assert client.get("/api/history").json()["lookups"] == 0
    client.get("/api/lookup", params={"domain": "hetzner.com"})
    body = client.get("/api/history").json()
    assert body["storage"] == "memory" and body["days_shown"] == 14
    assert body["lookups"] == 1 and body["days"][0]["counts"] == {"european": 1}
    assert body["since"].endswith("+00:00")

"""/api/stats/count serves unfiltered totals from a cache refreshed in the background."""

import asyncio
import json
import time

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from meshview import config, database, store
from meshview.models import Base, Packet, PacketSeen
from meshview.web_api import api


@pytest_asyncio.fixture
async def sessions(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions, raising=False)
    monkeypatch.setattr(api, "STATS_TOTALS", api.TotalsCache(ttl_seconds=300))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await add_packet(sessions, 1)
    yield sessions
    await engine.dispose()


async def add_packet(sessions, packet_id):
    # Recent, so the filtered counts (last day by default) include it too.
    now_us = int(time.time() * 1_000_000)
    async with sessions() as session:
        session.add(Packet(id=packet_id, from_node_id=1, import_time_us=now_us))
        session.add(PacketSeen(packet_id=packet_id, node_id=100, rx_time=0, import_time_us=now_us))
        await session.commit()


class Request:
    def __init__(self, **query):
        self.query = query


async def count(**query):
    response = await api.api_stats_count(Request(**query))
    return json.loads(response.text)


@pytest.mark.asyncio
async def test_unfiltered_totals_are_cached_until_they_expire(sessions):
    assert await count() == {"total_packets": 1, "total_seen": 1}

    await add_packet(sessions, 2)
    assert await count() == {"total_packets": 1, "total_seen": 1}

    # Once expired, the old totals are served while a refresh runs in the background.
    api.STATS_TOTALS.updated -= 301
    assert await count() == {"total_packets": 1, "total_seen": 1}
    await api.STATS_TOTALS.task
    assert await count() == {"total_packets": 2, "total_seen": 2}


@pytest.mark.asyncio
async def test_filtered_totals_are_not_cached(sessions):
    assert await count(from_node="1") == {"total_packets": 1, "total_seen": 1}
    await add_packet(sessions, 2)
    assert await count(from_node="1") == {"total_packets": 2, "total_seen": 2}


@pytest.mark.asyncio
async def test_concurrent_first_requests_count_once(sessions, monkeypatch):
    calls = 0
    real_count = store.get_total_packet_count

    async def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return await real_count(*args, **kwargs)

    monkeypatch.setattr(store, "get_total_packet_count", counting)
    results = await asyncio.gather(*(count() for _ in range(5)))
    assert calls == 1
    assert all(result == {"total_packets": 1, "total_seen": 1} for result in results)


@pytest.mark.asyncio
async def test_failed_refresh_keeps_the_previous_totals(sessions, monkeypatch):
    assert await count() == {"total_packets": 1, "total_seen": 1}

    async def failing(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "get_total_packet_count", failing)
    api.STATS_TOTALS.updated -= 301
    assert await count() == {"total_packets": 1, "total_seen": 1}
    await api.STATS_TOTALS.task
    assert await count() == {"total_packets": 1, "total_seen": 1}


@pytest.mark.asyncio
async def test_cancelled_request_does_not_cancel_shared_count(sessions, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_count():
        started.set()
        await release.wait()
        return 1

    monkeypatch.setattr(store, "get_total_packet_count", slow_count)
    first = asyncio.create_task(count())
    await started.wait()
    second = asyncio.create_task(count())
    await asyncio.sleep(0)
    first.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == {"total_packets": 1, "total_seen": 1}


@pytest.mark.parametrize("value, expected", [("15", 15), ("0", 300), ("-1", 300), ("bad", 300)])
def test_cache_interval(value, expected):
    assert config.stats_cache_seconds({"stats_cache_seconds": value}) == expected
    assert config.stats_cache_seconds({}) == 300


@pytest.mark.asyncio
async def test_startup_failure_and_retry(sessions, monkeypatch):
    from unittest.mock import AsyncMock

    cache = api.STATS_TOTALS
    packets = AsyncMock(side_effect=[RuntimeError("offline"), 1])
    monkeypatch.setattr(store, "get_total_packet_count", packets)
    await cache.start_refresh()
    for _ in range(10):
        with pytest.raises(api.web.HTTPServiceUnavailable) as error:
            await count()
        assert 1 <= int(error.value.headers["Retry-After"]) <= 60
    assert packets.await_count == 1
    cache.retry_at -= 61
    assert await count() == {"total_packets": 1, "total_seen": 1}
    assert packets.await_count == 2


@pytest.mark.asyncio
async def test_stale_warning_and_refresh_backoff(sessions, monkeypatch, caplog):
    from unittest.mock import AsyncMock

    cache = api.STATS_TOTALS
    original = await count()
    await add_packet(sessions, 2)
    packets = AsyncMock(side_effect=[RuntimeError("offline"), 2])
    monkeypatch.setattr(store, "get_total_packet_count", packets)
    cache.updated -= 601
    for _ in range(10):
        assert await count() == original
        await cache.task
    assert packets.await_count == 1
    assert caplog.text.count("Serving packet totals") == 1
    cache.retry_at -= 61
    assert await count() == original
    await cache.task
    assert await count() == {"total_packets": 2, "total_seen": 2}
    assert not cache.warned

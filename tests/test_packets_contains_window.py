"""A payload substring search on /api/packets only looks at a bounded time window."""

import time

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from meshtastic.protobuf.portnums_pb2 import PortNum
from meshview import database, store
from meshview.models import Base, Packet

HOUR_US = 3600 * 1_000_000


@pytest_asyncio.fixture
async def now_us(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "async_session", sessions, raising=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = int(time.time() * 1_000_000)
    async with sessions() as session:
        # Same payload text one hour, two days and three days old.
        for packet_id, age_hours in ((1, 1), (2, 48), (3, 72)):
            session.add(
                Packet(
                    id=packet_id,
                    portnum=PortNum.POSITION_APP,
                    from_node_id=1,
                    to_node_id=2,
                    payload=b"needle",
                    import_time_us=now - age_hours * HOUR_US,
                )
            )
        await session.commit()
    yield now
    await engine.dispose()


async def ids(**filters):
    return [packet.id for packet in await store.get_packets(**filters)]


@pytest.mark.asyncio
async def test_contains_searches_only_the_last_day(now_us):
    assert await ids(contains="needle") == [1]
    assert await ids(contains="needle", after=0) == [1]


@pytest.mark.asyncio
async def test_contains_window_follows_before(now_us):
    assert await ids(contains="needle", before=now_us - 47 * HOUR_US) == [2]
    assert await ids(contains="needle", before=now_us - 71 * HOUR_US) == [3]


@pytest.mark.asyncio
async def test_a_narrower_since_still_applies(now_us):
    assert await ids(contains="needle", after=now_us - 30 * 60 * 1_000_000) == []


@pytest.mark.asyncio
async def test_other_filters_are_not_bounded(now_us):
    assert await ids(portnum=PortNum.POSITION_APP) == [1, 2, 3]

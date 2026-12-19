import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import String, Text, and_, cast, func, not_, or_, select
from sqlalchemy.orm import lazyload

from meshtastic.protobuf.portnums_pb2 import PortNum
from meshview import database, models
from meshview.models import Node, Packet, PacketSeen, Traceroute

logger = logging.getLogger(__name__)

BROADCAST_NODE_ID = 0xFFFFFFFF

# A payload substring search cannot use an index: every packet in the time range is cast to
# text and compared. It looks at most this far back from `before` (or from now), so a
# substring that matches nothing cannot scan the whole table. Older packets are reached by
# paging with `before`.
CONTAINS_WINDOW_US = 24 * 3600 * 1_000_000


async def get_node(node_id):
    async with database.async_session() as session:
        result = await session.execute(select(Node).where(Node.node_id == node_id))
        return result.scalar_one_or_none()


async def get_fuzzy_nodes(query):
    async with database.async_session() as session:
        q = select(Node).where(
            Node.id.ilike(query + "%")
            | Node.long_name.ilike(query + "%")
            | Node.short_name.ilike(query + "%")
        )
        result = await session.execute(q)
        return result.scalars()


async def get_packets(
    from_node_id=None,
    to_node_id=None,
    node_id=None,  # legacy
    portnum=None,
    after=None,
    contains=None,  # substring search
    limit=50,
    channel=None,
    before=None,
):
    async with database.async_session() as session:
        stmt = select(models.Packet)
        conditions = []

        # Strict FROM filter
        if from_node_id is not None:
            conditions.append(models.Packet.from_node_id == from_node_id)

        # Strict TO filter
        if to_node_id is not None:
            conditions.append(models.Packet.to_node_id == to_node_id)

        # Legacy node_id (either direction)
        if node_id is not None:
            conditions.append(
                or_(
                    models.Packet.from_node_id == node_id,
                    models.Packet.to_node_id == node_id,
                )
            )

        if channel is not None:
            conditions.append(models.Packet.channel == channel)

        # Port filter
        if portnum is not None:
            conditions.append(models.Packet.portnum == portnum)

        # Timestamp filter using microseconds
        if after is not None:
            conditions.append(models.Packet.import_time_us > after)
        # Cursor for older pages: strictly before the oldest packet already shown.
        if before is not None:
            conditions.append(models.Packet.import_time_us < before)

        # Case-insensitive substring search on payload (BLOB → TEXT)
        if contains:
            newest_us = (
                before
                if before is not None
                else int(datetime.now(timezone.utc).timestamp() * 1_000_000)  # noqa: UP017
            )
            window_start_us = newest_us - CONTAINS_WINDOW_US
            if after is None or after < window_start_us:
                conditions.append(models.Packet.import_time_us > window_start_us)
            contains_lower = f"%{contains.lower()}%"
            payload_text = cast(models.Packet.payload, Text)
            conditions.append(func.lower(payload_text).like(contains_lower))
            # Direct text messages are shown as "<redacted>" by the API, so they must not be
            # searchable either: a match would reveal their contents one substring at a time.
            conditions.append(
                or_(
                    models.Packet.portnum != PortNum.TEXT_MESSAGE_APP,
                    models.Packet.to_node_id == BROADCAST_NODE_ID,
                )
            )

        # Apply WHERE conditions
        if conditions:
            stmt = stmt.where(and_(*conditions))

        # Order by newest first
        stmt = stmt.order_by(models.Packet.import_time_us.desc())

        # Limit
        stmt = stmt.limit(limit)

        # Run query
        result = await session.execute(stmt)
        return result.scalars().all()


async def get_packets_from(node_id=None, portnum=None, since=None, limit=500):
    async with database.async_session() as session:
        q = select(Packet)

        if node_id:
            q = q.where(Packet.from_node_id == node_id)
        if portnum:
            q = q.where(Packet.portnum == portnum)
        if since:
            now_us = int(datetime.now().timestamp() * 1_000_000)
            start_us = now_us - int(since.total_seconds() * 1_000_000)
            q = q.where(Packet.import_time_us > start_us)
        result = await session.execute(q.limit(limit).order_by(Packet.import_time_us.desc()))
        return result.scalars()


async def get_nodeinfo_payloads(node_id):
    """Return the payloads of every stored NODEINFO_APP packet from a node, newest first."""
    async with database.async_session() as session:
        result = await session.execute(
            select(Packet.payload)
            .where(Packet.from_node_id == node_id, Packet.portnum == PortNum.NODEINFO_APP)
            .order_by(Packet.import_time_us.desc().nulls_last())
        )
        return result.scalars().all()


async def get_packet(packet_id):
    async with database.async_session() as session:
        q = select(Packet).where(Packet.id == packet_id)
        result = await session.execute(q)
        return result.scalar_one_or_none()


async def get_packets_seen(packet_id):
    async with database.async_session() as session:
        result = await session.execute(
            select(PacketSeen)
            .where(PacketSeen.packet_id == packet_id)
            .order_by(PacketSeen.import_time_us.desc())
        )
        return result.scalars()


async def has_packets(node_id, portnum):
    async with database.async_session() as session:
        return bool(
            (
                await session.execute(
                    select(Packet.id).where(Packet.from_node_id == node_id).limit(1)
                )
            ).scalar()
        )


# Every TRACEROUTE message stores a row under its packet id, so anyone who can publish can add
# thousands. Real ones have a few dozen (one per gateway that heard it; the most seen in 17 days
# of bay-area traffic was 72), so only the earliest rows are used.
MAX_TRACEROUTE_ROWS = 200


async def get_traceroute(packet_id):
    async with database.async_session() as session:
        result = await session.execute(
            select(Traceroute)
            .where(Traceroute.packet_id == packet_id)
            .order_by(Traceroute.import_time_us)
            .limit(MAX_TRACEROUTE_ROWS)
        )
        return result.scalars()


async def get_traceroutes(since):
    if isinstance(since, datetime):
        since_us = int(since.timestamp() * 1_000_000)
    else:
        since_us = int(since)
    async with database.async_session() as session:
        stmt = (
            select(Traceroute)
            .where(Traceroute.import_time_us > since_us)
            .order_by(Traceroute.import_time_us)
        )
        stream = await session.stream_scalars(stmt)
        async for tr in stream:
            yield tr


async def get_mqtt_neighbors(since):
    now_us = int(datetime.now().timestamp() * 1_000_000)
    start_us = now_us - int(since.total_seconds() * 1_000_000)
    async with database.async_session() as session:
        result = await session.execute(
            select(PacketSeen, Packet)
            .join(Packet)
            .where(
                (PacketSeen.hop_limit == PacketSeen.hop_start)
                & (PacketSeen.hop_start != 0)
                & (PacketSeen.import_time_us > start_us)
            )
            .options(
                lazyload(Packet.from_node),
                lazyload(Packet.to_node),
            )
        )
        return result


async def get_total_node_count(channel: str = None) -> int:
    try:
        async with database.async_session() as session:
            now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)  # noqa: UP017
            cutoff_us = now_us - 86400 * 1_000_000
            q = select(func.count(Node.id)).where(Node.last_seen_us > cutoff_us)

            if channel:
                q = q.where(Node.channel == channel)

            result = await session.execute(q)
            return result.scalar()
    except Exception as e:
        print(f"An error occurred: {e}")
        return 0


async def get_top_traffic_nodes():
    try:
        async with database.async_session() as session:
            now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)  # noqa: UP017
            cutoff_us = now_us - 86400 * 1_000_000
            total_packets_sent = func.count(func.distinct(Packet.id)).label("total_packets_sent")
            total_times_seen = func.count(PacketSeen.packet_id).label("total_times_seen")

            stmt = (
                select(
                    Node.node_id,
                    Node.long_name,
                    Node.short_name,
                    Node.channel,
                    total_packets_sent,
                    total_times_seen,
                )
                .select_from(Node)
                .outerjoin(
                    Packet,
                    (Packet.from_node_id == Node.node_id) & (Packet.import_time_us >= cutoff_us),
                )
                .outerjoin(PacketSeen, PacketSeen.packet_id == Packet.id)
                .group_by(Node.node_id, Node.long_name, Node.short_name, Node.channel)
                .having(total_packets_sent > 0)
                .order_by(total_times_seen.desc())
            )

            rows = (await session.execute(stmt)).all()

            nodes = [
                {
                    'node_id': row[0],
                    'long_name': row[1],
                    'short_name': row[2],
                    'channel': row[3],
                    'total_packets_sent': row[4],
                    'total_times_seen': row[5],
                }
                for row in rows
            ]
            return nodes

    except Exception as e:
        print(f"Error retrieving top traffic nodes: {str(e)}")
        return []


async def get_node_traffic(node_id: int):
    try:
        async with database.async_session() as session:
            now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)  # noqa: UP017
            cutoff_us = now_us - 86400 * 1_000_000
            packet_count = func.count().label("packet_count")

            stmt = (
                select(Node.long_name, Packet.portnum, packet_count)
                .select_from(Packet)
                .join(Node, Packet.from_node_id == Node.node_id)
                .where(Node.node_id == node_id)
                .where(Packet.import_time_us >= cutoff_us)
                .group_by(Node.long_name, Packet.portnum)
                .order_by(packet_count.desc())
            )

            result = await session.execute(stmt)
            return [
                {
                    "long_name": row.long_name,
                    "portnum": row.portnum,
                    "packet_count": row.packet_count,
                }
                for row in result.all()
            ]

    except Exception as e:
        # Log the error or handle it as needed
        print(f"Error fetching node traffic: {str(e)}")
        return []


# Fields /api/nodes can sort on, and those compared case-insensitively.
NODE_SORT_FIELDS = (
    "short_name",
    "long_name",
    "hw_model",
    "firmware",
    "role",
    "channel",
    "last_lat",
    "last_long",
    "last_altitude",
    "is_mqtt_gateway",
    "first_seen_us",
    "last_seen_us",
    "node_id",
)
NODE_TEXT_FIELDS = frozenset({"short_name", "long_name", "hw_model", "firmware", "role", "channel"})
NODE_FACET_FIELDS = ("role", "channel", "hw_model", "firmware")


def _node_conditions(
    node_id=None,
    role=None,
    channel=None,
    hw_model=None,
    days_active=None,
    firmware=None,
    search=None,
    ids=None,
    is_mqtt_gateway=None,
    has_position=None,
):
    """WHERE conditions shared by the node list, its count and its facets."""
    conditions = [Node.last_seen_us.is_not(None)]
    if node_id is not None:
        try:
            node_id_int = int(node_id)
        except (TypeError, ValueError):
            node_id_int = node_id
        conditions.append(Node.node_id == node_id_int)
    if role is not None:
        conditions.append(Node.role == role.upper())
    if channel is not None:
        conditions.append(Node.channel == channel)
    if hw_model is not None:
        conditions.append(Node.hw_model == hw_model)
    if firmware is not None:
        conditions.append(Node.firmware == firmware)
    if days_active is not None:
        now_us = int(datetime.now(timezone.utc).timestamp() * 1_000_000)  # noqa: UP017
        cutoff_us = now_us - int(timedelta(days_active).total_seconds() * 1_000_000)
        conditions.append(Node.last_seen_us > cutoff_us)
    if ids is not None:
        conditions.append(Node.node_id.in_(ids))
    if is_mqtt_gateway is not None:
        conditions.append(
            Node.is_mqtt_gateway.is_(True)
            if is_mqtt_gateway
            else or_(Node.is_mqtt_gateway.is_(False), Node.is_mqtt_gateway.is_(None))
        )
    if has_position is not None:
        # The map treats a zero coordinate as no position at all.
        located = and_(
            Node.last_lat.is_not(None),
            Node.last_long.is_not(None),
            Node.last_lat != 0,
            Node.last_long != 0,
        )
        conditions.append(located if has_position else not_(located))
    if search:
        # Like the node list's search box: names, decimal node id or "!hex" id.
        term = search.strip().lower()
        conditions.append(
            or_(
                func.lower(Node.long_name).contains(term, autoescape=True),
                func.lower(Node.short_name).contains(term, autoescape=True),
                func.lower(Node.id).contains(term, autoescape=True),
                cast(Node.node_id, String).contains(term, autoescape=True),
            )
        )
    return conditions


async def get_nodes(
    node_id=None,
    role=None,
    channel=None,
    hw_model=None,
    days_active=None,
    *,
    sort=None,
    descending=False,
    limit=None,
    offset=0,
    **filters,
):
    """
    Fetches nodes from the database based on optional filtering criteria.

    Parameters:
        node_id, role (converted to uppercase), channel, hw_model, days_active: as before.
        filters: firmware, search, ids, is_mqtt_gateway and has_position (see
            _node_conditions).
        sort, descending: one of NODE_SORT_FIELDS; text compares case-insensitively and
            missing values go last either way. Without sort, the historical order
            (short_name as stored, case-sensitive). Ties break on node_id, so pages
            never overlap.
        limit, offset: an optional page of the result.

    Returns:
        list: A list of Node objects that match the given criteria.
    """
    try:
        async with database.async_session() as session:
            conditions = _node_conditions(node_id, role, channel, hw_model, days_active, **filters)
            if sort is None:
                order = Node.short_name.asc()
            else:
                column = getattr(Node, sort)
                key = func.lower(column) if sort in NODE_TEXT_FIELDS else column
                order = (key.desc() if descending else key.asc()).nulls_last()
            query = select(Node).where(*conditions).order_by(order, Node.node_id.asc())
            if offset:
                query = query.offset(offset)
            if limit is not None:
                query = query.limit(limit)

            result = await session.execute(query)
            return result.scalars().all()

    except Exception:
        logger.exception("error reading DB")
        return []  # Return an empty list in case of failure


async def count_nodes(**filters):
    """How many nodes match the same filters as get_nodes."""
    async with database.async_session() as session:
        query = select(func.count()).select_from(Node).where(*_node_conditions(**filters))
        return (await session.execute(query)).scalar_one()


async def get_node_facets(**filters):
    """Distinct values with their node counts for each of NODE_FACET_FIELDS."""
    conditions = _node_conditions(**filters)
    facets = {}
    async with database.async_session() as session:
        for field in NODE_FACET_FIELDS:
            column = getattr(Node, field)
            rows = await session.execute(
                select(column, func.count())
                .where(*conditions)
                .group_by(column)
                .order_by(func.count().desc(), column)
            )
            facets[field] = [{"value": value, "count": count} for value, count in rows.all()]
    return facets


async def get_packet_stats(
    period_type: str = "day",
    length: int = 14,
    channel: str | None = None,
    portnum: int | None = None,
    to_node: int | None = None,
    from_node: int | None = None,
):
    now = datetime.now(timezone.utc)  # noqa: UP017

    if period_type == "hour":
        start_time = now - timedelta(hours=length)
        time_format_sqlite = "%Y-%m-%d %H:00"
        time_format_pg = "YYYY-MM-DD HH24:00"
    elif period_type == "day":
        start_time = now - timedelta(days=length)
        time_format_sqlite = "%Y-%m-%d"
        time_format_pg = "YYYY-MM-DD"
    else:
        raise ValueError("period_type must be 'hour' or 'day'")

    async with database.async_session() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            period_expr = func.to_char(
                func.to_timestamp(Packet.import_time_us / 1_000_000.0),
                time_format_pg,
            )
        else:
            period_expr = func.strftime(
                time_format_sqlite,
                func.datetime(Packet.import_time_us / 1_000_000, "unixepoch"),
            )

        q = select(
            period_expr.label("period"),
            func.count().label("count"),
        ).where(Packet.import_time_us >= int(start_time.timestamp() * 1_000_000))

        # Filters
        if channel:
            q = q.where(func.lower(Packet.channel) == channel.lower())
        if portnum is not None:
            q = q.where(Packet.portnum == portnum)
        if to_node is not None:
            q = q.where(Packet.to_node_id == to_node)
        if from_node is not None:
            q = q.where(Packet.from_node_id == from_node)

        q = q.group_by('period').order_by('period')

        result = await session.execute(q)
        data = [{"period": row.period, "count": row.count} for row in result]

        return {
            "period_type": period_type,
            "length": length,
            "channel": channel,
            "portnum": portnum,
            "to_node": to_node,
            "from_node": from_node,
            "data": data,
        }


async def get_channels_in_period(period_type: str = "hour", length: int = 24):
    """
    Returns a sorted list of distinct channels used in packets over a given period.
    period_type: "hour" or "day"
    length: number of hours or days to look back
    """
    now_us = int(datetime.utcnow().timestamp() * 1_000_000)

    if period_type == "hour":
        delta_us = length * 3600 * 1_000_000
    elif period_type == "day":
        delta_us = length * 86400 * 1_000_000
    else:
        raise ValueError("period_type must be 'hour' or 'day'")

    start_us = now_us - delta_us

    async with database.async_session() as session:
        stmt = (
            select(Packet.channel)
            .where(Packet.import_time_us >= start_us)
            .distinct()
            .order_by(Packet.channel)
        )

        result = await session.execute(stmt)

        channels = [ch for ch in result.scalars().all() if ch is not None]

        return channels


async def get_total_packet_count(
    period_type: str | None = None,
    length: int | None = None,
    channel: str | None = None,
    from_node: int | None = None,
    to_node: int | None = None,
):
    """
    Count total packets, with ALL filters optional.
    If no filters -> return ALL packets ever.
    Uses import_time_us (microseconds).
    """

    # CASE 1: no filters -> count everything
    if (
        period_type is None
        and length is None
        and channel is None
        and from_node is None
        and to_node is None
    ):
        async with database.async_session() as session:
            q = select(func.count(Packet.id))
            res = await session.execute(q)
            return res.scalar() or 0

    # CASE 2: filtered mode -> compute time window using import_time_us
    now_us = int(datetime.now().timestamp() * 1_000_000)

    if period_type is None:
        period_type = "day"
    if length is None:
        length = 1

    if period_type == "hour":
        start_time_us = now_us - (length * 3600 * 1_000_000)
    elif period_type == "day":
        start_time_us = now_us - (length * 86400 * 1_000_000)
    else:
        raise ValueError("period_type must be 'hour' or 'day'")

    async with database.async_session() as session:
        q = select(func.count(Packet.id)).where(Packet.import_time_us >= start_time_us)

        if channel:
            q = q.where(func.lower(Packet.channel) == channel.lower())
        if from_node:
            q = q.where(Packet.from_node_id == from_node)
        if to_node:
            q = q.where(Packet.to_node_id == to_node)

        res = await session.execute(q)
        return res.scalar() or 0


async def get_total_packet_seen_count(
    packet_id: int | None = None,
    period_type: str | None = None,
    length: int | None = None,
    channel: str | None = None,
    from_node: int | None = None,
    to_node: int | None = None,
):
    """
    Count total PacketSeen rows.
    - If packet_id is provided -> count only that packet's seen entries.
    - Otherwise match EXACT SAME FILTERS as get_total_packet_count.
    Uses import_time_us for time window.
    """

    # SPECIAL CASE: direct packet_id lookup
    if packet_id is not None:
        async with database.async_session() as session:
            q = select(func.count(PacketSeen.packet_id)).where(PacketSeen.packet_id == packet_id)
            res = await session.execute(q)
            return res.scalar() or 0

    # No filters -> return ALL seen entries
    if (
        period_type is None
        and length is None
        and channel is None
        and from_node is None
        and to_node is None
    ):
        async with database.async_session() as session:
            q = select(func.count(PacketSeen.packet_id))
            res = await session.execute(q)
            return res.scalar() or 0

    # Compute time window
    now_us = int(datetime.now().timestamp() * 1_000_000)

    if period_type is None:
        period_type = "day"
    if length is None:
        length = 1

    if period_type == "hour":
        start_time_us = now_us - (length * 3600 * 1_000_000)
    elif period_type == "day":
        start_time_us = now_us - (length * 86400 * 1_000_000)
    else:
        raise ValueError("period_type must be 'hour' or 'day'")

    # JOIN Packet so we can apply identical filters
    async with database.async_session() as session:
        q = (
            select(func.count(PacketSeen.packet_id))
            .join(Packet, Packet.id == PacketSeen.packet_id)
            .where(Packet.import_time_us >= start_time_us)
        )

        if channel:
            q = q.where(func.lower(Packet.channel) == channel.lower())
        if from_node:
            q = q.where(Packet.from_node_id == from_node)
        if to_node:
            q = q.where(Packet.to_node_id == to_node)

        res = await session.execute(q)
        return res.scalar() or 0

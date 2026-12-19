"""Add packet index on channel and import_time_us

Revision ID: e72cc8485956
Revises: 44612e74a798
Create Date: 2026-12-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e72cc8485956"
down_revision: str | None = "44612e74a798"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "idx_packet_channel_time_us"


def upgrade() -> None:
    # /api/packets?channel=... reads the newest packets of one channel. Without this index the
    # database walks every packet newest first, so a channel with no packets scans the table.
    inspector = sa.inspect(op.get_bind())
    if INDEX_NAME not in {index["name"] for index in inspector.get_indexes("packet")}:
        op.create_index(
            INDEX_NAME,
            "packet",
            ["channel", sa.text("import_time_us DESC")],
            unique=False,
        )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="packet")

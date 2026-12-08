"""index conversations by store and last activity for the dashboard list

The dashboard lists a store's most recently active conversations, and its handoff
queue is the same list filtered by status. The only index on conversations was its
primary key, so every load read and sorted the conversations of every store: about
470 ms at 500,000 conversations, against well under a millisecond with this index.

Built CONCURRENTLY so a deploy does not block chat writes on a large table.

Revision ID: 0009
Revises: 0008
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS conversations_tenant_updated "
            "ON conversations (tenant_id, updated_at DESC)"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS conversations_tenant_updated")

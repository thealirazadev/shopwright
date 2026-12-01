"""index traces by tenant and time for the monthly cost cap

With TENANT_MONTHLY_COST_CAP_USD set, every chat message sums this month's
input and output tokens over the store's traces. The only index on traces was
(conversation_id, turn), so that sum read the whole table, which grows with
every model and tool call of every store. This index answers it from the index
alone (the token columns are included), reading only the store's rows for the
current month.

Built CONCURRENTLY so a deploy does not block chat writes on a large table.

Revision ID: 0008
Revises: 0007
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS traces_tenant_created "
            "ON traces (tenant_id, created_at) INCLUDE (input_tokens, output_tokens)"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS traces_tenant_created")

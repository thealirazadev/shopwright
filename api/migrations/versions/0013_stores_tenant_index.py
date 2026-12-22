"""index stores by tenant

The chat and merchant APIs look up a token's store by tenant on every request, to refuse a
token whose store has uninstalled. stores was only indexed by shop domain.

Revision ID: 0013
Revises: 0012
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX stores_tenant_id ON stores (tenant_id)")


def downgrade() -> None:
    op.execute("DROP INDEX stores_tenant_id")

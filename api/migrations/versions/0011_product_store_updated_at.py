"""keep the store's own last-update time for each product

Shopify does not deliver product webhooks in order, so an older edit could arrive after a newer
one and overwrite it until the next full sync. The store's updated_at is kept here, and a
product webhook older than it is skipped. NULL means unknown: the next update applies.

Revision ID: 0011
Revises: 0010
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE products ADD COLUMN store_updated_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE products DROP COLUMN store_updated_at")

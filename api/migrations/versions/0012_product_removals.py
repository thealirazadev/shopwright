"""remember removed products so a late webhook cannot bring them back

Removing a product deletes its row, and with it the store_updated_at that migration 0011 uses
to skip stale webhooks. A create or update that was sent before the delete but arrives after
it then finds nothing to compare against and puts the product back, where it stays until the
next full sync. Each removal is kept here with the time it happened: a later create or update
dated at or before that time is skipped, and a newer one applies and clears the row.

Revision ID: 0012
Revises: 0011
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

TENANT_POLICY = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE product_removals (
            tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            external_id text NOT NULL,
            removed_at timestamptz NOT NULL,
            PRIMARY KEY (tenant_id, external_id)
        )
        """
    )
    op.execute("ALTER TABLE product_removals ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE product_removals FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON product_removals USING ({TENANT_POLICY})")


def downgrade() -> None:
    op.execute("DROP TABLE product_removals")

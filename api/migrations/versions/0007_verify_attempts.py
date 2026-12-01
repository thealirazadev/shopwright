"""order verification attempts per client, for the per-IP limit on verify_customer

The per-conversation limit (three attempts) does not stop a client that opens a
new conversation for every guess. Each verify_customer call records one row
keyed by the client's address, so attempts can be counted across conversations.
The address is stored as an HMAC, not in the clear, and rows older than the
limit's window are deleted as new attempts come in. Tenant-scoped with forced
RLS (ADR-003): the limit applies per store.

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TENANT_POLICY = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE verify_attempts (
            id bigserial PRIMARY KEY,
            tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
            client_key text NOT NULL,
            attempted_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("ALTER TABLE verify_attempts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE verify_attempts FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON verify_attempts USING ({TENANT_POLICY})")
    op.execute(
        "CREATE INDEX verify_attempts_client ON verify_attempts "
        "(tenant_id, client_key, attempted_at)"
    )
    op.execute("CREATE INDEX verify_attempts_age ON verify_attempts (tenant_id, attempted_at)")


def downgrade() -> None:
    op.execute("DROP TABLE verify_attempts")

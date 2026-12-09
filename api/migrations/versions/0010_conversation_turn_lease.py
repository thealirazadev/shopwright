"""a per-conversation turn lease, so a chat turn holds no lock while the model runs

A chat turn used to keep its transaction, and a row lock on the conversation, open for the
whole agent loop, model calls included. Each waiting shopper held a pooled connection, so a
few slow model replies exhausted the pool for every store. Now a turn takes this lease in a
short transaction, runs the model outside any transaction, and saves only while the lease is
still its own. A second message to the conversation meanwhile is refused with 409. The lease
expires, so a turn that crashed does not block its conversation for good.

Revision ID: 0010
Revises: 0009
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE conversations
            ADD COLUMN turn_lease_id uuid,
            ADD COLUMN turn_lease_until timestamptz
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE conversations DROP COLUMN turn_lease_id, DROP COLUMN turn_lease_until")

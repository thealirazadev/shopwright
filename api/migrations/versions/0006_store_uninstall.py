"""mark stores uninstalled instead of keeping a live token

Shopify revokes the access token when a merchant uninstalls the app, then sends
shop/redact about 48 hours later. Between the two the store row has to stay so
the redact webhook can still find the tenant, but the token must go: it is
NULLed and uninstalled_at records when. A reinstall writes a new token and
clears uninstalled_at.

Revision ID: 0006
Revises: 0005
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE stores
            ALTER COLUMN access_token DROP NOT NULL,
            ADD COLUMN uninstalled_at timestamptz
        """
    )


def downgrade() -> None:
    # An uninstalled store has no token to restore; drop it rather than invent one.
    op.execute("DELETE FROM stores WHERE access_token IS NULL")
    op.execute(
        """
        ALTER TABLE stores
            DROP COLUMN uninstalled_at,
            ALTER COLUMN access_token SET NOT NULL
        """
    )

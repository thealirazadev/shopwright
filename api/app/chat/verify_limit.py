"""Per-client limit on order verification attempts.

verify_customer is also limited per conversation (app.agent.tools), but a client
can open a new conversation for every guess. This limit counts attempts per
store and client address across conversations, in Postgres, so it holds across
workers and restarts (architecture.md, agent tools).
"""

import hashlib
import hmac
import uuid

from sqlalchemy import Engine, text

from app.db import tenant_connection

# Expired rows are deleted a batch at a time as new attempts come in.
_PRUNE_BATCH = 500


def client_key(address: str, secret: str) -> str:
    """Key a client address with the server secret, so the table holds no raw IPs."""
    return hmac.new(secret.encode(), address.encode(), hashlib.sha256).hexdigest()


class PostgresVerifyLimiter:
    """Allows at most ``limit`` verification attempts per client and store in a rolling window.

    Each attempt is recorded in its own short transaction: it counts even if the chat turn
    that made it later rolls back, and no lock is held while the model runs. A limit of 0
    turns the check off.
    """

    def __init__(
        self,
        engine: Engine,
        tenant_id: uuid.UUID,
        client: str,
        limit: int,
        window_seconds: int,
    ) -> None:
        self._engine = engine
        self._tenant_id = tenant_id
        self._client = client
        self._limit = limit
        self._window = window_seconds

    def allow(self) -> bool:
        """Record one attempt, or return False without recording if the client is over."""
        if self._limit <= 0:
            return True
        params = {"client": self._client, "window": self._window}
        with tenant_connection(self._engine, self._tenant_id) as conn:
            # Serialize one client's attempts on one store, so parallel requests cannot all
            # read the same count and get past the limit together.
            conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"verify:{self._tenant_id}:{self._client}"},
            )
            conn.execute(
                text(
                    """
                    DELETE FROM verify_attempts WHERE id IN (
                        SELECT id FROM verify_attempts
                        WHERE attempted_at < now() - make_interval(secs => :window)
                        LIMIT :batch FOR UPDATE SKIP LOCKED
                    )
                    """
                ),
                {"window": self._window, "batch": _PRUNE_BATCH},
            )
            used: int = conn.execute(
                text(
                    "SELECT count(*) FROM verify_attempts WHERE client_key = :client "
                    "AND attempted_at >= now() - make_interval(secs => :window)"
                ),
                params,
            ).scalar_one()
            if used >= self._limit:
                return False
            conn.execute(
                text("INSERT INTO verify_attempts (tenant_id, client_key) VALUES (:t, :client)"),
                {"t": self._tenant_id, "client": self._client},
            )
        return True

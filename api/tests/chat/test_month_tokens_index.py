"""The monthly cost cap query runs on every chat message, so it must not scan all traces."""

import json
import uuid

from sqlalchemy import Engine, text

from app.chat.router import MONTH_TOKENS_SQL
from app.db import tenant_connection


def test_the_monthly_token_sum_uses_the_tenant_time_index_under_rls(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    query = MONTH_TOKENS_SQL.text.replace(":t", f"'{tenants[0]}'::uuid")
    with tenant_connection(app_engine, tenants[0]) as conn:
        # Rule the table scan out, so the plan shows whether the index can serve this query
        # at all with the RLS policy applied, whatever the size of the test table.
        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = conn.execute(text(f"EXPLAIN (FORMAT JSON) {query}")).scalar_one()

    assert '"Index Name": "traces_tenant_created"' in json.dumps(plan)
